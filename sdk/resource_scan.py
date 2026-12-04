"""资源存在性扫描：判断项目在各地域部署了哪些资源及其数量（只探测列表，不删除）。

扫描结果用于 Web「自动清理」模式：扫描全地域全资源类型，返回命中资源的数量清单。
探测以 (唯一 Region, 资源类型) 为粒度并发执行；项目级全局资源（UGN/PathX/
GlobalSSH/GlobalRDP）每个项目只探测一次。返回 150: Service unavailable 的服务
对会被加入 unavailable 集合，后续探测直接跳过（复用删除引擎的判定逻辑）。
"""

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from sdk.delete_all_resources import (
    DEFAULT_FIREWALL_NAMES,
    _ipv6gw_json_describe,
    _is_service_unavailable,
    get_client,
)

# 扫描并发上限（describe 为只读操作，10 并发对 API 温和）
SCAN_MAX_WORKERS = 10

# 不参与自动扫描的资源类型：VPC/Subnet 每个地域存在默认 VPC/默认子网，恒有资源；
# 误删默认 VPC 风险高，需用户手动选择
AUTO_MATCH_EXCLUDED = {"VPC", "Subnet"}


# ---------- 探测函数：client 已绑定 Region + ProjectId，返回资源数量（0 = 无） ----------


def _firewall_count(client):
    """防火墙：只统计非默认防火墙（默认防火墙不允许删除，不算资源）。"""
    fws = client.unet().describe_firewall({"Limit": 100}).get("DataSet", [])
    return sum(1 for fw in fws if fw.get("Name") not in DEFAULT_FIREWALL_NAMES)


def _uwan_count(client):
    """UWAN：CE 网关与 POPGW 虚拟路由器数量之和。"""
    ce = client.uwsc().invoke("DescribeCEGateway", {"Backend": "UWSC"})
    pg = client.uwsc().invoke("DescribePOPGW", {"Backend": "UWSC"})
    return len(ce.get("VPNInfos") or []) + len(pg.get("POPGWInfos") or [])


def _ipsecvpn_count(client):
    """IPSecVPN：隧道、VPN 网关、客户 VPN 网关数量之和。"""
    return (
        len(client.ipsecvpn().describe_vpn_tunnel().get("DataSet") or [])
        + len(client.ipsecvpn().describe_vpn_gateway().get("DataSet") or [])
        + len(client.ipsecvpn().describe_remote_vpn_gateway().get("DataSet") or [])
    )


def _pathx_count(client):
    """PathX（项目级全局资源）：UGA/UPath/SSL/UGA3 数量之和。"""
    p = client.pathx()
    return (
        len(p.describe_uga_instance({"Limit": 400}).get("UGAList") or [])
        + len(p.describe_upath().get("UPathSet") or [])
        + len(p.describe_path_xssl({"Limit": 400}).get("DataSet") or [])
        + len(p.describe_uga_3instance({"Limit": 1000}).get("ForwardInstanceInfos") or [])
    )


# 地域级资源：每个 (唯一 Region, 资源类型) 探测一次
REGION_SCAN_OPERATIONS = [
    ("UHost", lambda c: len(c.uhost().describe_uhost_instance().get("UHostSet") or [])),
    ("UDisk", lambda c: len(c.udisk().describe_udisk().get("DataSet") or [])),
    ("NATGW", lambda c: len(c.vpc().describe_natgw().get("DataSet") or [])),
    ("UNI", lambda c: len(c.vpc().describe_network_interface().get("NetworkInterfaceSet") or [])),
    ("ALB", lambda c: len(c.ulb().describe_load_balancers().get("LoadBalancers") or [])),
    ("NLB", lambda c: len(c.nlb().describe_network_load_balancers().get("NetworkLoadBalancers") or [])),
    ("EIP", lambda c: len(c.unet().describe_eip().get("EIPSet") or [])),
    ("UWAN", _uwan_count),
    ("IPSecVPN", _ipsecvpn_count),
    ("SecurityGroup", lambda c: len(c.vpc().describe_sec_group().get("DataSet") or [])),
    ("Firewall", _firewall_count),
    ("ACL", lambda c: len(c.vpc().describe_network_acl().get("AclList") or [])),
    ("IPv6GW", lambda c: len(_ipv6gw_json_describe(c, "DescribeIpv6Gateways", {"Limit": 100}).get("Ipv6GatewayInfos") or [])),
    ("UAAA", lambda c: len(c.uaaa().describe_app_repo().get("DataSet") or [])),
]

# 项目级全局资源：与地域无关，每个项目只探测一次（使用第一个 Region 的 client）
GLOBAL_SCAN_OPERATIONS = [
    ("UGN", lambda c: len(c.ugn().list_ugn().get("UGNs") or [])),
    ("PathX", _pathx_count),
    ("GlobalSSH", lambda c: len(c.pathx().describe_global_ssh_instance().get("InstanceSet") or [])),
    ("GlobalRDP", lambda c: len(c.pathx().invoke("DescribeGlobalRDPInstance", {}).get("InstanceSet") or [])),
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
    """扫描单个项目，返回项目内各地域的资源数量。

    Args:
        regions: 唯一 Region 列表（有序去重，由调用方提供）
        unavailable: set[(region, resource_name)] — 已知返回 150 的服务对（跳过不探测）；
            扫描中新发现的 150 对会加入该集合（只加地域级对，全局资源不缓存）
        progress_cb: callable(dict)，每个探测完成时调用一次，dict 含
            project_id/region/resource/status/done/total 字段，hit 事件额外含 count；
            status ∈ {"hit", "empty", "unavailable", "error", "skipped"}；region 为 None 表示全局资源
        stop_event: 设置后不再提交新探测、不再收集结果

    Returns:
        {"regions": {region: {resource: count}}, "resources": {resource: total_count}, "errors": int}
    """
    hits_regions = {}
    hits_resources = {}
    errors = 0
    done = 0
    # 每个 (region, 地域级资源) 对要么探测、要么发 skipped，全局资源各探测一次，
    # 因此 total 恒为这个常量，done 必定精确到达 total
    total = len(regions) * len(REGION_SCAN_OPERATIONS) + len(GLOBAL_SCAN_OPERATIONS)

    def _stopped():
        return stop_event is not None and stop_event.is_set()

    def _emit(region, name, status, count=None, message=None):
        nonlocal done
        done += 1
        if progress_cb is not None:
            ev = {
                "project_id": project_id,
                "region": region,
                "resource": name,
                "status": status,
                "done": done,
                "total": total,
            }
            if count is not None:
                ev["count"] = count
            if message is not None:
                ev["message"] = message
            progress_cb(ev)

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
            count = int(func(client))
            return task, ("hit" if count > 0 else "empty"), count, None
        except Exception as e:
            if _is_service_unavailable(e):
                return task, "unavailable", 0, None
            return task, "error", 0, str(e)

    executor = ThreadPoolExecutor(max_workers=SCAN_MAX_WORKERS)
    try:
        futures = {executor.submit(_probe_one, t): t for t in tasks if not _stopped()}
        for fut in as_completed(futures):
            if _stopped():
                break
            task, status, count, message = fut.result()
            _, region, name, _ = task
            if status == "unavailable":
                # 只缓存地域级不可用对；全局资源服务可用性与地域无关，不缓存
                if region is not None and unavailable is not None:
                    unavailable.add((region, name))
            elif status == "hit":
                if region is None:
                    hits_resources[name] = count
                else:
                    hits_regions.setdefault(region, {})[name] = count
                    hits_resources[name] = hits_resources.get(name, 0) + count
            elif status == "error":
                errors += 1
            _emit(region, name, status, count if status == "hit" else None, message)
    finally:
        executor.shutdown(wait=True, cancel_futures=_stopped())

    return {"regions": hits_regions, "resources": hits_resources, "errors": errors}
