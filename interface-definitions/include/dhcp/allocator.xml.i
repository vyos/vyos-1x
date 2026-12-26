<!-- include start from dhcp/allocator.xml.i -->
<leafNode name="allocator">
  <properties>
    <help>Distribution strategy for unused IP addresses</help>
    <completionHelp>
      <list>iterative random flq</list>
    </completionHelp>
    <valueHelp>
      <format>iterative</format>
      <description>Distribute unused IP addresses sequentially (default)</description>
    </valueHelp>
    <valueHelp>
      <format>random</format>
      <description>Unused IP addresses to distribute are chosen at random</description>
    </valueHelp>
    <valueHelp>
      <format>flq</format>
      <description>Distribute unused IP addresses from an in-memory queue for rapid performance.\n\t\t\tUse caution - consumes more memory and may delay server startup and\n\t\t\treconfiguration times, especially for subnets wider than /16.</description>
    </valueHelp>
    <constraint>
      <regex>(iterative|random|flq)</regex>
    </constraint>
  </properties>
</leafNode>
<!-- include end -->
