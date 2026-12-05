"""虚拟网关换机断时长单 VLAN 演练台。

模块划分：
- ``app.frames``  样例以太网帧（Ethernet II / IPv4 / ICMP / ARP）的手工编解码；
- ``app.models``  FastAPI 请求/响应模型与参数校验；
- ``app.engine``  单 VLAN 虚拟网络、UDP 帧隧道、交换机 MAC 学习/老化/泛洪、
                  探测与无偿 ARP 时间线、恢复度量；
- ``app.main``    FastAPI 路由、/docs 接口与内置控制台页面。
"""

__version__ = "1.0.0"
