/*
 * Copyright VyOS maintainers and contributors <maintainers@vyos.io>
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License version 2 or later as
 * published by the Free Software Foundation.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program.  If not, see <http://www.gnu.org/licenses/>.
 *
 */

#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <time.h>
#include <stdint.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <errno.h>
#include <syslog.h>
#include <zmq.h>
#include "mkjson.h"

/*
 *
 *
 */

#if DEBUG
#define DEBUG_ON 1
#else
#define DEBUG_ON 0
#endif
#define debug_print(fmt, ...) \
    do { if (DEBUG_ON) fprintf(stderr, fmt, ##__VA_ARGS__); } while (0)
#define debug_call(f) \
    do { if (DEBUG_ON) f; } while (0)

#define SOCKET_FILE "/run/vyos-configd.sock"
#define SOCKET_PATH "ipc://" SOCKET_FILE

/*
 * Deciding whether vyos-configd is available must not depend on how quickly
 * its Python thread is scheduled (T9762). The ZMQ connection itself is set up
 * by libzmq's I/O thread inside the daemon, independent of the GIL, so:
 *  - CONNECT_TIMEOUT_MS bounds the wait for a listening daemon; a missing or
 *    stale socket fails here.
 *  - REPLY_TIMEOUT_MS bounds the wait for the init reply of a daemon which is
 *    listening, and is generous - a busy or descheduled daemon is not a
 *    missing daemon.
 */
#define CONNECT_TIMEOUT_MS 1000
#define REPLY_TIMEOUT_MS   30000

#define GET_ACTIVE "cli-shell-api --show-active-only --show-show-defaults --show-ignore-edit showConfig"
#define GET_SESSION "cli-shell-api --show-working-only --show-show-defaults --show-ignore-edit showConfig"

#define COMMIT_MARKER "/var/tmp/initial_in_commit"
#define QUEUE_MARKER "/var/tmp/last_in_queue"

#define FRR_RENDER "/usr/libexec/vyos/vyos-frr-render.py"
#define PYTHON3 "/usr/bin/python3"

enum {
    SUCCESS =      1 << 0,
    ERROR_COMMIT = 1 << 1,
    ERROR_DAEMON = 1 << 2,
    PASS =         1 << 3,
    ERROR_COMMIT_APPLY = 1 << 4
};

int initialization(void *, char *);
int pass_through(char **, int);
int frr_render(char *);
void leave_hint(char *);

double get_posix_clock_time(void);

static char * s_recv_string (void *, int);

int main(int argc, char* argv[])
{
    // string for node data: conf_mode script and tagnode, if applicable
    char string_node_data[256];
    string_node_data[0] = '\0';

    void *context = zmq_ctx_new();
    void *requester = zmq_socket(context, ZMQ_REQ);

    int ex_index;
    int init_timeout = 0;
    int last = 0;

    // Only queue messages on a completed connection, so a send to an absent
    // daemon times out instead of blocking forever, and never hang on exit
    int immediate = 1, linger = 0;
    int snd_timeout = CONNECT_TIMEOUT_MS, rcv_timeout = REPLY_TIMEOUT_MS;
    zmq_setsockopt(requester, ZMQ_IMMEDIATE, &immediate, sizeof(immediate));
    zmq_setsockopt(requester, ZMQ_LINGER, &linger, sizeof(linger));
    zmq_setsockopt(requester, ZMQ_SNDTIMEO, &snd_timeout, sizeof(snd_timeout));
    zmq_setsockopt(requester, ZMQ_RCVTIMEO, &rcv_timeout, sizeof(rcv_timeout));

    debug_print("Connecting to vyos-configd ...\n");
    zmq_connect(requester, SOCKET_PATH);

    for (int i = 1; i < argc ; i++) {
        strncat(&string_node_data[0], argv[i], 127);
    }

    debug_print("data to send: %s\n", string_node_data);

    char *test = strstr(string_node_data, "VYOS_TAGNODE_VALUE");
    ex_index = test ? 2 : 1;

    char *env_tmp = getenv("VYATTA_CONFIG_TMP");
    if (env_tmp == NULL) {
        fprintf(stderr, "Error: Environment variable VYATTA_CONFIG_TMP is not set.\n");
        exit(EXIT_FAILURE);
    }
    char *pid_str = strdup(env_tmp);
    strsep(&pid_str, "_");
    debug_print("config session pid: %s\n", pid_str);

    // Consume the marker before talking to the daemon, else it is left behind
    // for the next commit when the daemon can not be used here
    if (access(QUEUE_MARKER, F_OK) != -1) {
        last = 1;
        remove(QUEUE_MARKER);
    }

    if (access(COMMIT_MARKER, F_OK) != -1) {
        init_timeout = initialization(requester, pid_str);
        if (!init_timeout) remove(COMMIT_MARKER);
    }

    // if initial communication failed, pass through execution of script
    if (init_timeout) {
        zmq_close(requester);
        zmq_ctx_destroy(context);
        int ret = pass_through(argv, ex_index);
        // The conf-mode scripts do not render FRR, only the daemon does -
        // without this the FRR reload of this commit is silently skipped
        if (last && frr_render(pid_str) != 0) ret = -1;
        return ret;
    }

    char error_code[1];
    debug_print("Sending node data ...\n");
    char *string_node_data_msg = mkjson(MKJSON_OBJ, 3,
                                        MKJSON_STRING, "type", "node",
                                        MKJSON_BOOL, "last", last,
                                        MKJSON_STRING, "data", &string_node_data[0]);

    zmq_send(requester, string_node_data_msg, strlen(string_node_data_msg), 0);
    zmq_recv(requester, error_code, 1, 0);
    debug_print("Received node data receipt with error_code\n");

    char msg_size_str[7];
    zmq_recv(requester, msg_size_str, 6, 0);
    msg_size_str[6] = '\0';
    int msg_size = (int)strtol(msg_size_str, NULL, 16);
    debug_print("msg_size: %d\n", msg_size);

    char *msg = s_recv_string(requester, msg_size);
    printf("%s", msg);
    free(msg);

    free(string_node_data_msg);

    int err = (int)error_code[0];
    int ret = 0;

    if (err & PASS) {
        debug_print("Received PASS\n");
        ret = pass_through(argv, ex_index);
    }

    if (err & ERROR_DAEMON) {
        debug_print("Received ERROR_DAEMON\n");
        ret = pass_through(argv, ex_index);
    }

    // The daemon renders FRR only for a last script it handled itself
    if (last && (err & (PASS | ERROR_DAEMON))) {
        if (frr_render(pid_str) != 0) ret = -1;
    }

    if (err & ERROR_COMMIT) {
        debug_print("Received ERROR_COMMIT\n");
        ret = -1;
    }

    if (err & ERROR_COMMIT_APPLY) {
        debug_print("Received ERROR_COMMIT_APPLY\n");
        leave_hint(pid_str);
        ret = -1;
    }

    zmq_close(requester);
    zmq_ctx_destroy(context);

    return ret;
}

int initialization(void* Requester, char* pid_val)
{
    char *active_str = NULL;
    size_t active_len = 0;

    char *session_str = NULL;
    size_t session_len = 0;

    char *empty_string = "\n";

    char buffer[16];

    double prev_time_value, time_value;
    double time_diff;

    const char *sudo_user = getenv("SUDO_USER");
    if (!sudo_user) sudo_user = "nobody";
    debug_print("sudo_user is %s\n", sudo_user);

    const char *temp_config_dir = getenv("VYATTA_TEMP_CONFIG_DIR");
    if (!temp_config_dir) temp_config_dir = "";
    debug_print("temp_config_dir is %s\n", temp_config_dir);

    const char *changes_only_dir = getenv("VYATTA_CHANGES_ONLY_DIR");
    if (!changes_only_dir) changes_only_dir = "";
    debug_print("changes_only_dir is %s\n", changes_only_dir);

    // Daemon stopped cleanly: its socket is gone, do not wait at all
    if (access(SOCKET_FILE, F_OK) == -1) {
        syslog(LOG_WARNING, "vyos-configd socket %s missing, "
               "running conf-mode scripts directly", SOCKET_FILE);
        return -1;
    }

    debug_print("Sending init announcement\n");
    char *init_announce = mkjson(MKJSON_OBJ, 1,
                                 MKJSON_STRING, "type", "init");

    debug_call(prev_time_value = get_posix_clock_time());

    const char *stage = NULL;
    int stage_ms = 0, err = 0;

    if (zmq_send(Requester, init_announce, strlen(init_announce), 0) == -1) {
        err = errno;
        stage = "accept a connection";
        stage_ms = CONNECT_TIMEOUT_MS;
    } else if (zmq_recv(Requester, buffer, sizeof(buffer), 0) == -1) {
        err = errno;
        stage = "answer";
        stage_ms = REPLY_TIMEOUT_MS;
    }
    free(init_announce);

    if (stage) {
        // Not silent: a fallback changes how this commit is applied
        syslog(LOG_WARNING, "vyos-configd did not %s within %d ms (%s), "
               "running conf-mode scripts directly",
               stage, stage_ms, zmq_strerror(err));
        return -1;
    }

    debug_call(time_value = get_posix_clock_time());
    debug_print("Received init receipt\n");
    debug_call(time_diff = time_value - prev_time_value);
    debug_print("time elapse %f\n", time_diff);

    FILE *fp_a = popen(GET_ACTIVE, "r");
    getdelim(&active_str, &active_len, '\0', fp_a);
    int ret = pclose(fp_a);

    if (!ret) {
        debug_print("Sending active config\n");
        zmq_send(Requester, active_str, active_len - 1, 0);
        zmq_recv(Requester, buffer, 16, 0);
        debug_print("Received active receipt\n");
    } else {
        debug_print("Sending empty active config\n");
        zmq_send(Requester, empty_string, 0, 0);
        zmq_recv(Requester, buffer, 16, 0);
        debug_print("Received active receipt\n");
    }

    free(active_str);

    FILE *fp_s = popen(GET_SESSION, "r");
    getdelim(&session_str, &session_len, '\0', fp_s);
    pclose(fp_s);

    debug_print("Sending session config\n");
    zmq_send(Requester, session_str, session_len - 1, 0);
    zmq_recv(Requester, buffer, 16, 0);
    debug_print("Received session receipt\n");

    free(session_str);

    debug_print("Sending config session pid\n");
    zmq_send(Requester, pid_val, strlen(pid_val), 0);
    zmq_recv(Requester, buffer, 16, 0);
    debug_print("Received pid receipt\n");

    debug_print("Sending config session sudo_user\n");
    zmq_send(Requester, sudo_user, strlen(sudo_user), 0);
    zmq_recv(Requester, buffer, 16, 0);
    debug_print("Received sudo_user receipt\n");

    debug_print("Sending config session temp_config_dir\n");
    zmq_send(Requester, temp_config_dir, strlen(temp_config_dir), 0);
    zmq_recv(Requester, buffer, 16, 0);
    debug_print("Received temp_config_dir receipt\n");

    debug_print("Sending config session changes_only_dir\n");
    zmq_send(Requester, changes_only_dir, strlen(changes_only_dir), 0);
    zmq_recv(Requester, buffer, 16, 0);
    debug_print("Received changes_only_dir receipt\n");

    return 0;
}

int pass_through(char **argv, int ex_index)
{
    char **newargv = NULL;
    pid_t child_pid;

    if (ex_index > 1) {
        putenv(argv[ex_index - 1]);
    }
    // conf_mode scripts are not executable - run them through the interpreter,
    // reusing the slot in front of the script for it
    newargv = &argv[ex_index - 1];
    newargv[0] = PYTHON3;

    debug_print("pass-through invoked\n");

    if ((child_pid=fork()) < 0) {
        debug_print("fork() failed\n");
        return -1;
    } else if (child_pid == 0) {
        if (-1 == execv(PYTHON3, newargv)) {
            debug_print("pass_through execve failed %s: %s\n",
                        argv[ex_index], strerror(errno));
            return -1;
        }
    } else if (child_pid > 0) {
        int status;
        pid_t wait_pid = waitpid(child_pid, &status, 0);
         if (wait_pid < 0) {
             debug_print("waitpid() failed\n");
             return -1;
         } else if (wait_pid == child_pid) {
             if (WIFEXITED(status)) {
                 debug_print("child exited with code %d\n",
                             WEXITSTATUS(status));
                 return WEXITSTATUS(status);
             }
         }
    }

    return 0;
}

int frr_render(char *pid_val)
{
    pid_t child_pid;
    int status;

    // Nothing to fall back to, e.g. during a partial package upgrade
    if (access(FRR_RENDER, X_OK) == -1) {
        debug_print("%s is not available\n", FRR_RENDER);
        return 0;
    }

    debug_print("rendering FRR configuration without the daemon\n");

    if ((child_pid=fork()) < 0) {
        debug_print("frr_render fork() failed\n");
        return -1;
    } else if (child_pid == 0) {
        char *newargv[] = { FRR_RENDER, NULL };
        if (-1 == execv(FRR_RENDER, newargv)) {
            fprintf(stderr, "frr_render execv failed %s: %s\n",
                    FRR_RENDER, strerror(errno));
            exit(EXIT_FAILURE);
        }
    }

    if (waitpid(child_pid, &status, 0) != child_pid) {
        debug_print("frr_render waitpid() failed\n");
        return -1;
    }

    if (WIFEXITED(status) && WEXITSTATUS(status) == 0) {
        return 0;
    }

    // Same treatment as an apply error reported by the daemon
    leave_hint(pid_val);

    return -1;
}

void leave_hint(char *pid_val)
{
    char tmp_str[16];
    mode_t omask = umask(0);
    snprintf(tmp_str, sizeof(tmp_str), "/tmp/apply_%s", pid_val);
    open(tmp_str, O_CREAT|O_RDWR|O_TRUNC, 0666);
    chown(tmp_str, 1002, 102);
    umask(omask);
}

#ifdef _POSIX_MONOTONIC_CLOCK
double get_posix_clock_time(void)
{
    struct timespec ts;

    if (clock_gettime(CLOCK_MONOTONIC, &ts) == 0) {
        return (double) (ts.tv_sec + ts.tv_nsec / 1000000000.0);
    } else {
        return 0;
    }
}
#else
double get_posix_clock_time(void)
{return (double)0;}
#endif

//  Receive string from socket and convert into C string
static char * s_recv_string (void *socket, int bufsize) {
    char * buffer = (char *)malloc(bufsize+1);
    int size = zmq_recv(socket, buffer, bufsize, 0);
    if (size == -1)
        return NULL;
    if (size > bufsize)
        size = bufsize;
    buffer[size] = '\0';
    return buffer;
}
