<!-- include start from haproxy/alpn.xml.i -->
<leafNode name="alpn">
  <properties>
    <help>Application-Layer Protocol Negotiation</help>
    <completionHelp>
      <list>http1.1 http2</list>
    </completionHelp>
    <valueHelp>
      <format>http1.1</format>
      <description>HTTP/1.1</description>
    </valueHelp>
    <valueHelp>
      <format>http2</format>
      <description>HTTP/2</description>
    </valueHelp>
    <constraint>
      <regex>(http1\.1|http2)</regex>
    </constraint>
    <multi/>
  </properties>
  <defaultValue>http1.1</defaultValue>
</leafNode>
<!-- include end -->
