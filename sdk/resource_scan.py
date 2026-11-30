"""资源存在性扫描：判断项目在各地域部署了哪些资源（只探测列表，不删除）。

扫描结果用于 Web 前端「自动匹配」功能：勾选项目后自动勾选有资源的地域和资源类型。

探测以 (唯一 Region, 资源类型) 为粒度并发执行；项目级全局资源（UGN/PathX/
GlobalSSH/GlobalRDP）每个项目只探测一次。返回 150: Service unavailable 的服务
对会被加入 unavailable 缓存，后续扫描直接跳过（复用删除引擎的判定逻辑）。
"""

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from sdk.delete_all_resources import (
    DEFAULT_FIREWALL_NAMES,
    _is_service_unavailable,
    get_client,
)

# 扫描并发上限（describe 为只读操作，10 并发对 API 温和）
SCAN_MAX_WORKERS = 10

# 不参与自动匹配的资源类型：VPC/Subnet 每个地域存在默认 VPC/默认子网，恒有资源；
# 自动勾选会误选默认资源，误删默认 VPC 风险高，需用户手动选择
AUTO_MATCH_EXCLUDED = {"VPC", "Subnet"}


# ---------- 存在性探测函数：client 已绑定 Region + ProjectId ----------


def _firewall_present(client):
    """防火墙：只统计非默认防火墙（默认防火墙不允许删除，不算资源）。"""
    fws = client.unet().describe_firewall({"Limit": 100}).get("DataSet", [])
    return any(fw.get("Name") not in DEFAULT_FIREWALL_NAMES for fw in fws)


def _uwan_present(client):
    """UWAN：CE 网关或 POPGW 虚拟路由器任一存在即算有资源。"""
    ce = client.uwsc().invoke("DescribeCEGateway", {"Backend": "UWSC"})
    if ce.get("VPNInfos"):
        return True
    pg = client.uwsc().invoke("DescribePOPGW", {"Backend": "UWSC"})
    return bool(pg.get("POPGWInfos"))


def _ipsecvpn_present(client):
    """IPSecVPN：隧道、VPN 网关、客户 VPN 网关任一存在即算有资源。"""
    if client.ipsecvpn().describe_vpn_tunnel().get("DataSet"):
        return True
    if client.ipsecvpn().describe_vpn_gateway().get("DataSet"):
        return True
    return bool(client.ipsecvpn().describe_remote_vpn_gateway().get("DataSet"))


def _pathx_present(client):
    """PathX（项目级全局资源）：UGA/UPath/SSL/UGA3 任一存在即算有资源。"""
    p = client.pathx()
    if p.describe_uga_instance({"Limit": 400}).get("UGAList"):
        return True
    if p.describe_upath().get("UPathSet"):
        return True
    if p.describe_path_xssl({"Limit": 400}).get("DataSet"):
        return True
    return bool(p.describe_uga_3instance({"Limit": 1000}).get("ForwardInstanceInfos"))


# 地域级资源：每个 (唯一 Region, 资源类型) 探测一次
REGION_SCAN_OPERATIONS = [
    ("UHost", lambda c: bool(c.uhost().describe_uhost_instance().get("UHostSet"))),
    ("UDisk", lambda c: bool(c.udisk().describe_udisk().get("DataSet"))),
    ("NATGW", lambda c: bool(c.vpc().describe_natgw().get("DataSet"))),
    ("UNI", lambda c: bool(c.vpc().describe_network_interface().get("NetworkInterfaceSet"))),
    ("ALB", lambda c: bool(c.ulb().describe_load_balancers().get("LoadBalancers"))),
    ("NLB", lambda c: bool(c.nlb().describe_network_load_balancers().get("NetworkLoadBalancers"))),
    ("EIP", lambda c: bool(c.unet().describe_eip().get("EIPSet"))),
    ("UWAN", _uwan_present),
    ("IPSecVPN", _ipsecvpn_present),
    ("SecurityGroup", lambda c: bool(c.vpc().describe_sec_group().get("DataSet"))),
    ("Firewall", _firewall_present),
    ("ACL", lambda c: bool(c.vpc().describe_network_acl().get("AclList"))),
    ("IPv6GW", lambda c: bool(c.ipv6gw().describe_ipv_6gateways({"Limit": 100}).get("Ipv6GatewayInfos"))),
    ("UAAA", lambda c: bool(c.uaaa().describe_app_repo().get("DataSet"))),
]

# 项目级全局资源：与地域无关，每个项目只探测一次（使用第一个 Region 的 client）
GLOBAL_SCAN_OPERATIONS = [
    ("UGN", lambda c: bool(c.ugn().list_ugn().get("UGNs"))),
    ("PathX", _pathx_present),
    ("GlobalSSH", lambda c: bool(c.pathx().describe_global_ssh_instance().get("InstanceSet"))),
    ("GlobalRDP", lambda c: bool(c.pathx().invoke("DescribeGlobalRDPInstance", {}).get("InstanceSet"))),
]


def scan_project_resources(
    public_key,
    private_key,
    base_url,
    project_id,
    regions,
    unavailable=None,
    progress_cb=None,
    stop_event=None,
):
    """扫描单个项目，返回项目内各地域的资源存在性。

    Args:
        regions: 唯一 Region 列表（有序去重，由调用方提供）
        unavailable: set[(region, resource_name)] — 已知返回 150 的服务对（跳过不探测）；
            扫描中新发现的 150 对会加入该集合（只加地域级对，全局资源不缓存）
        progress_cb: callable(dict)，每个探测完成时调用一次，dict 含
            project_id/region/resource/status/done/total 字段；
            status ∈ {"hit", "empty", "unavailable", "error"}；region 为 None 表示全局资源
        stop_event: 设置后不再提交新探测、不再收集结果

    Returns:
        {"regions": {region: set(resource_names)}, "resources": set(resource_names), "errors": int}
    """
    hits_regions = {}
    hits_resources = set()
    errors = 0
    done = 0
    # 每个 (region, 地域级资源) 对要么探测、要么发 skipped，全局资源各探测一次，
    # 因此 total 恒为这个常量，done 必定精确到达 total
    total = len(regions) * len(REGION_SCAN_OPERATIONS) + len(GLOBAL_SCAN_OPERATIONS)

    def _stopped():
        return stop_event is not None and stop_event.is_set()

    def _emit(region, name, status):
        nonlocal done
        done += 1
        if progress_cb is not None:
            progress_cb({
                "project_id": project_id,
                "region": region,
                "resource": name,
                "status": status,
                "done": done,
                "total": total,
            })

    tasks = []
    # 已缓存不可用的对：跳过探测，但发 skipped 事件，保证 done 能到达 total
    for region in regions:
        for name, func in REGION_SCAN_OPERATIONS:
            if unavailable is not None and (region, name) in unavailable:
                _emit(region, name, "skipped")
            else:
                tasks.append((project_id, region, name, func))
    for name, func in GLOBAL_SCAN_OPERATIONS:
        tasks.append((project_id, None, name, func))

    if not tasks:
        return {"regions": hits_regions, "resources": hits_resources, "errors": errors}

    def _probe_one(task):
        _, region, name, func = task
        # 全局资源使用第一个 Region 的 client（服务为项目级，与地域无关）
        probe_region = region if region is not None else regions[0]
        try:
            client = get_client(probe_region, project_id, public_key, private_key, base_url)
            has = bool(func(client))
            return task, "hit" if has else "empty"
        except Exception as e:
            if _is_service_unavailable(e):
                return task, "unavailable"
            return task, "error"

    executor = ThreadPoolExecutor(max_workers=SCAN_MAX_WORKERS)
    try:
        futures = {executor.submit(_probe_one, t): t for t in tasks if not _stopped()}
        for fut in as_completed(futures):
            if _stopped():
                break
            task, status = fut.result()
            _, region, name, _ = task
            if status == "unavailable":
                # 只缓存地域级不可用对；全局资源服务可用性与地域无关，不缓存
                if region is not None and unavailable is not None:
                    unavailable.add((region, name))
            elif status == "hit":
                if region is None:
                    hits_resources.add(name)
                else:
                    hits_regions.setdefault(region, set()).add(name)
                    hits_resources.add(name)
            elif status == "error":
                errors += 1
            _emit(region, name, status)
    finally:
        executor.shutdown(wait=True, cancel_futures=_stopped())

    return {"regions": hits_regions, "resources": hits_resources, "errors": errors}
