#!/usr/bin/env python3
"""
聚合资源删除脚本
按顺序删除: uhost -> udisk -> natgw -> uni -> alb -> nlb -> eip -> ugn -> pathx -> globalsh -> globalrdp -> uwan -> ipsecvpn -> secgroup -> firewall -> acl -> ipv6gw -> subnet -> vpc
删除失败时跳过并记录日志
"""

from ucloud.client import Client
from concurrent.futures import ThreadPoolExecutor
import logging
import json
import os
import threading
import time

import requests
import urllib3


def _suppress_insecure_warnings():
    """抑制 InsecureRequestWarning：对 api.ucloud.cn 的 https 请求（SDK 表单路径与
    _ipv6gw_json_describe）均不校验证书（网关证书链不可验证，与 SDK 自身行为一致），
    不抑制时每个请求向 stderr 打一条警告，刷屏 Flask 控制台。幂等，可重复调用。"""
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


_suppress_insecure_warnings()

# 创建 logger（不在模块级别添加任何 handlers，由调用方负责配置）
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# 禁用 ucloud 库的日志
ucloud_logger = logging.getLogger("ucloud")
ucloud_logger.disabled = True

# 资源列表内并发删除上限（runner_core 仅在并行清理模式下传入该值，串行模式传 1）
LIST_CONCURRENCY = 5


def _for_each_concurrent(items, worker, stop_event, limit=LIST_CONCURRENCY):
    """对列表内各项并发执行 worker(item)，并发上限 limit。

    每个 worker 内部自行处理异常与日志（与串行逐项逻辑一致）。
    stop_event 置位后不再启动新项；已启动的项在各自检查点收尾。
    limit <= 1 时退化为串行。
    """
    if limit <= 1:
        for item in items:
            if _stopped(stop_event):
                return
            worker(item)
        return
    executor = ThreadPoolExecutor(max_workers=limit)
    try:
        for item in items:
            if _stopped(stop_event):
                break
            executor.submit(worker, item)
    finally:
        executor.shutdown(wait=True, cancel_futures=_stopped(stop_event))


def _parse_create_time(raw):
    """解析 CreateTime 为 int；缺失/空/非整数返回 None。"""
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def filter_by_create_time(items, start_ts, end_ts):
    """返回 CreateTime 落在 [start_ts, end_ts] 内的资源。

    start_ts/end_ts 为 Unix 秒（None 表示该侧不设界）。
    缺 CreateTime 或无法转 int 的资源视为匹配（保留）。
    """
    if start_ts is None and end_ts is None:
        return items

    def _match(it):
        ct = _parse_create_time(it.get("CreateTime"))
        if ct is None:
            return True
        if start_ts is not None and ct < start_ts:
            return False
        if end_ts is not None and ct > end_ts:
            return False
        return True

    return [it for it in items if _match(it)]


def count_unknown_create_time(items):
    """统计 CreateTime 缺失/空/非整数的资源数量。"""
    return sum(1 for it in items if _parse_create_time(it.get("CreateTime")) is None)


def setup_file_logging():
    """配置文件日志 handler，仅在命令行直接运行时调用"""
    log_dir = os.path.join(os.path.dirname(__file__), "logs")
    os.makedirs(log_dir, exist_ok=True)
    info_log_file = os.path.join(log_dir, "info.log")
    error_log_file = os.path.join(log_dir, "error.log")

    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    info_handler = logging.FileHandler(info_log_file, encoding='utf-8')
    info_handler.setLevel(logging.INFO)
    info_handler.addFilter(lambda record: record.levelno < logging.ERROR)
    info_handler.setFormatter(formatter)

    error_handler = logging.FileHandler(error_log_file, encoding='utf-8')
    error_handler.setLevel(logging.ERROR)
    error_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)

    logger.addHandler(info_handler)
    logger.addHandler(error_handler)
    logger.addHandler(console_handler)

    return info_log_file, error_log_file

def _load_projects_config():
    """从 sdk/config.json 加载项目配置，仅 CLI 模式使用"""
    config_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    if not os.path.exists(config_file):
        raise FileNotFoundError(
            f"未找到配置文件: {config_file}\n"
            "请复制 config.json.example 为 config.json 并填写公私钥和项目ID"
        )
    with open(config_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("projects", [])


def get_client(region, project_id, public_key, private_key, base_url=None):
    """创建 UCloud 客户端"""
    config = {
        "region": region,
        "project_id": project_id,
        "public_key": public_key,
        "private_key": private_key,
    }
    if base_url:
        config["base_url"] = base_url
    return Client(config)


def fetch_project_list(public_key, private_key, base_url=None):
    """获取项目列表，返回按 CreateTime 升序排列的项目列表。

    供 Web/GUI 在填写公钥私钥后自动拉取项目，供用户选择。
    调用失败时返回空列表并记录 ERROR 日志。

    返回格式: [{"project_id": "...", "name": "...", "create_time": 123}, ...]
    """
    config = {
        "public_key": public_key,
        "private_key": private_key,
    }
    if base_url:
        config["base_url"] = base_url
    try:
        client = Client(config)
        resp = client.uaccount().get_project_list()
        projects = resp.get("ProjectSet", [])
        # 按创建时间升序（最旧的在最前）
        sorted_projects = sorted(
            projects,
            key=lambda p: int(p.get("CreateTime") or 0),
            reverse=False,
        )
        return [
            {
                "project_id": p["ProjectId"],
                "name": p.get("ProjectName", p["ProjectId"]),
                "create_time": p.get("CreateTime"),
            }
            for p in sorted_projects
            if "ProjectId" in p
        ]
    except Exception as e:
        logger.error(f"获取项目列表失败: {e}")
        return []


def validate_credentials(public_key, private_key, base_url=None):
    """校验公私钥是否有效（以能否成功调用 GetProjectList 为准）。

    返回 (ok, message)；ok 为 True 表示公私钥有效。零项目但密钥有效也返回 True。
    """
    config = {
        "public_key": public_key,
        "private_key": private_key,
    }
    if base_url:
        config["base_url"] = base_url
    try:
        client = Client(config)
        client.uaccount().get_project_list()
        return True, ""
    except Exception as e:
        return False, str(e)


def _interruptible_sleep(seconds, stop_event=None):
    """分段 sleep，每 0.5 秒检查一次停止信号；stop_event 为 None 时退化为普通 sleep"""
    if stop_event is None:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if stop_event.is_set():
            return
        time.sleep(0.5)


def _stopped(stop_event):
    return stop_event is not None and stop_event.is_set()


def _is_service_unavailable(e):
    """返回 150: Service unavailable 表示该地域未部署该服务，应跳过而非报错。"""
    error_msg = str(e)
    return 'Service unavailable' in error_msg or '150' in error_msg


def _ipv6gw_json_describe(client, action, params=None):
    """IPv6GW 描述请求：签名 JSON POST（保持 int 参数类型）。

    公共网关的 IPv6GW 后端按 JSON 类型解析请求体：SDK 的表单编码（以及
    查询串）必然把所有参数变成字符串，字符串型 Limit/Offset 会被拒绝
    （230: Can't parse request body）；JSON body 中传 int 即正常。生产与
    test03 网关均支持签名 JSON（与 SDK 相同的签名算法），故统一走 JSON。
    """
    base_url = client.config.base_url or "https://api.ucloud.cn"
    payload = {
        "Action": action,
        "ProjectId": client.config.project_id,
        "Region": client.config.region,
    }
    if params:
        payload.update(params)
    payload["PublicKey"] = client.credential.public_key
    payload["Signature"] = client.credential.verify_ac(payload)
    resp = requests.post(base_url, json=payload, verify=False, timeout=30)
    data = resp.json()
    if int(data.get("RetCode", -1)) != 0:
        # 与 SDK 异常同构：错误码与消息可被 _is_service_unavailable 判定
        raise Exception(f"{action} - {data.get('RetCode')}: {data.get('Message')}")
    return data


def delete_uhosts(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 UHost 实例"""
    try:
        resp = client.uhost().describe_uhost_instance()
        uhost_items = resp.get('UHostSet', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(uhost_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        uhosts = [uhost['UHostId'] for uhost in filter_by_create_time(uhost_items, start_ts, end_ts) if 'UHostId' in uhost]
        terminated_any = threading.Event()

        def _delete_one(uhostid):
            if _stopped(stop_event):
                return
            try:
                logger.info(f"[{loc_name}] 正在关闭项目:{project_id} 下的UHost: {uhostid}...")
                client.uhost().poweroff_uhost_instance({'UHostId': uhostid})
                _interruptible_sleep(10, stop_event)
                describe_resp = client.uhost().describe_uhost_instance({'UHostId': uhostid})
                state = describe_resp['UHostSet'][0].get('State')
                if state == 'Stopped':
                    client.uhost().terminate_uhost_instance({
                        'UHostId': uhostid,
                        "ReleaseEIP": "true",
                        "ReleaseUDisk": "true",
                    })
                    time.sleep(1)
                    terminated_any.set()
                    logger.info(f"[{loc_name}] 项目:{project_id} 下的UHost: {uhostid} 已删除")
                else:
                    logger.warning(f"[{loc_name}] 项目:{project_id} UHost: {uhostid} 状态为 {state}，跳过删除")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除UHost {uhostid} 失败: {e}")

        _for_each_concurrent(uhosts, _delete_one, stop_event, item_limit)

        # UHost 销毁后云端异步卸载关联数据盘，等待一段时间避免后续删除 UDisk 时报错
        if terminated_any.is_set():
            wait_seconds = 15
            logger.info(f"[{loc_name}] 项目:{project_id} 等待 {wait_seconds} 秒，确保数据盘完成卸载...")
            _interruptible_sleep(wait_seconds, stop_event)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取UHost列表失败: {e}")


def delete_udisks(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 UDisk 实例"""
    try:
        resp = client.udisk().describe_udisk()
        udisk_items = resp.get('DataSet', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(udisk_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        udisks = [udisk['UDiskId'] for udisk in filter_by_create_time(udisk_items, start_ts, end_ts) if 'UDiskId' in udisk]

        def _delete_one(udiskid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 UDisk: {udiskid}...")
                client.udisk().delete_udisk({'UDiskId': udiskid, "Zone": zone})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 UDisk: {udiskid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除UDisk {udiskid} 失败: {e}")

        _for_each_concurrent(udisks, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取UDisk列表失败: {e}")


def delete_natgws(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 NAT 网关"""
    try:
        resp = client.vpc().describe_natgw()
        natgw_items = resp.get("DataSet", [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(natgw_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        natgws = [natgw['NATGWId'] for natgw in filter_by_create_time(natgw_items, start_ts, end_ts) if 'NATGWId' in natgw]

        def _delete_one(natgwid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 NATGW: {natgwid}...")
                client.vpc().delete_natgw({'NATGWId': natgwid, "ReleaseEip": "true"})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 NATGW: {natgwid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除NATGW {natgwid} 失败: {e}")

        _for_each_concurrent(natgws, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取NATGW列表失败: {e}")


def delete_unis(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 UNI 虚拟网卡"""
    try:
        resp = client.vpc().describe_network_interface()
        uni_items = resp.get("NetworkInterfaceSet", [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(uni_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        unis = [uni['InterfaceId'] for uni in filter_by_create_time(uni_items, start_ts, end_ts) if 'InterfaceId' in uni]

        def _delete_one(uniid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 UNI: {uniid}...")
                client.vpc().delete_network_interface({'InterfaceId': uniid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 UNI: {uniid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除UNI {uniid} 失败: {e}")

        _for_each_concurrent(unis, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取UNI列表失败: {e}")


def delete_albs(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 ALB 负载均衡"""
    try:
        resp = client.ulb().describe_load_balancers()
        lb_items = resp.get("LoadBalancers", [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(lb_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        loadbalancers = [lb['LoadBalancerId'] for lb in filter_by_create_time(lb_items, start_ts, end_ts) if 'LoadBalancerId' in lb]

        def _delete_one(lbid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 ALB: {lbid}...")
                client.ulb().delete_load_balancer({'LoadBalancerId': lbid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 ALB: {lbid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除ALB {lbid} 失败: {e}")

        _for_each_concurrent(loadbalancers, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取ALB列表失败: {e}")


def delete_nlbs(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 NLB 网络负载均衡"""
    try:
        resp = client.nlb().describe_network_load_balancers()
        nlb_items = resp.get('NetworkLoadBalancers', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(nlb_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        nlbs = [lb['NetworkLoadBalancerId'] for lb in filter_by_create_time(nlb_items, start_ts, end_ts) if 'NetworkLoadBalancerId' in lb]

        def _delete_one(nlbid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 NLB: {nlbid}...")
                client.nlb().delete_network_load_balancer({'NetworkLoadBalancerId': nlbid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 NLB: {nlbid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除NLB {nlbid} 失败: {e}")

        _for_each_concurrent(nlbs, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取NLB列表失败: {e}")


def delete_ugns(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 UGN 云联网"""
    try:
        # 查询 UGN 列表
        resp = client.ugn().list_ugn()
        ugn_items = resp.get('UGNs', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(ugn_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        ugns = filter_by_create_time(ugn_items, start_ts, end_ts)
        ugn_ids = [ugn['UGNID'] for ugn in ugns if 'UGNID' in ugn]

        # 第一步：删除 UGN 绑定的带宽包
        def _delete_bw_packages(ugnid):
            try:
                bw_resp = client.ugn().get_simple_ugn_bw_packages({'UGNID': ugnid})
                bw_packages = bw_resp.get('BwPackages', [])
                package_ids = [pkg['PackageID'] for pkg in bw_packages if 'PackageID' in pkg]

                if package_ids:
                    for pkg_id in package_ids:
                        if _stopped(stop_event):
                            return
                        # 默认带宽包（default- 开头）不可删除，跳过
                        if pkg_id.startswith('default-'):
                            logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 带宽包 {pkg_id} 为默认带宽包，跳过删除")
                            continue
                        try:
                            logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 正在删除带宽包: {pkg_id}...")
                            client.ugn().invoke('DeleteUGNBwPackage', {
                                'UGNID': ugnid,
                                'BwPackageID': pkg_id
                            })
                            time.sleep(1)
                            logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 删除带宽包: {pkg_id} 成功")
                        except Exception as e:
                            logger.warning(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 删除带宽包 {pkg_id} 失败: {e}")
                else:
                    logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 没有绑定带宽包")
            except Exception as e:
                logger.error(f"[{loc_name}] 项目: {project_id} 获取 UGN {ugnid} 带宽包列表失败: {e}")

        _for_each_concurrent(ugn_ids, _delete_bw_packages, stop_event, item_limit)

        # 第二步：清理 UGN 路由策略（策略依附于 UGN，须在解绑网络实例前清理）
        def _delete_route_policies(ugnid):
            try:
                policies_resp = client.ugn().describe_simple_ugn({'UGNID': ugnid})
                policies = policies_resp.get('Policies', [])
                policy_ids = [p['PolicyId'] for p in policies if p.get('PolicyId')]

                if policy_ids:
                    logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 找到 {len(policy_ids)} 条路由策略，正在删除...")
                    try:
                        client.ugn().delete_route_policy({'UGNID': ugnid, 'PolicyIds': policy_ids})
                        time.sleep(1)
                        logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 删除路由策略成功")
                    except Exception as e:
                        logger.warning(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 删除路由策略失败: {e}")
                else:
                    logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 没有路由策略")
            except Exception as e:
                logger.error(f"[{loc_name}] 项目: {project_id} 获取 UGN {ugnid} 路由策略列表失败: {e}")

        _for_each_concurrent(ugn_ids, _delete_route_policies, stop_event, item_limit)

        # 第三步：解绑 UGN 绑定的网络实例
        def _detach_networks(ugnid):
            try:
                # 获取 UGN 绑定的网络实例
                networks_resp = client.ugn().describe_simple_ugn({'UGNID': ugnid})
                networks = networks_resp.get('Networks', [])
                network_ids = [net['NetworkID'] for net in networks if 'NetworkID' in net]

                if network_ids:
                    logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 绑定了 {len(network_ids)} 个网络实例，正在解绑...")
                    try:
                        # 使用 invoke 方法调用 DetachUGNNetworks
                        client.ugn().invoke('DetachUGNNetworks', {
                            'UGNID': ugnid,
                            'Networks': network_ids
                        })
                        time.sleep(2)
                        logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 解绑网络实例成功")
                    except Exception as e:
                        logger.warning(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 解绑网络实例失败: {e}")
                else:
                    logger.info(f"[{loc_name}] 项目: {project_id} UGN {ugnid} 没有绑定网络实例")
            except Exception as e:
                logger.error(f"[{loc_name}] 项目: {project_id} 获取 UGN {ugnid} 网络实例列表失败: {e}")

        _for_each_concurrent(ugn_ids, _detach_networks, stop_event, item_limit)

        # 第四步：删除所有 UGN
        def _delete_ugn(ugnid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 UGN: {ugnid}...")
                # 使用 invoke 方法调用 DelUGN
                client.ugn().invoke('DelUGN', {'UGNID': ugnid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 UGN: {ugnid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除UGN {ugnid} 失败: {e}")

        _for_each_concurrent(ugn_ids, _delete_ugn, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取UGN列表失败: {e}")


def delete_pathx(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 PathX 资源：UGA 加速配置 -> UPath 加速线路 -> SSL 证书 -> UGA3 实例"""
    # 第一步：删除 UGA 加速配置（依附 UPath 线路和 SSL 证书，须先删除）
    try:
        resp = client.pathx().describe_uga_instance({'Limit': 400})
        uga_items = resp.get('UGAList', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(uga_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        uga_ids = [u['UGAId'] for u in filter_by_create_time(uga_items, start_ts, end_ts) if 'UGAId' in u]

        def _delete_uga(ugaid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 UGA 加速配置: {ugaid}...")
                client.pathx().delete_uga_instance({'UGAId': ugaid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 UGA 加速配置: {ugaid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除 UGA 加速配置 {ugaid} 失败: {e}")

        _for_each_concurrent(uga_ids, _delete_uga, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if _is_service_unavailable(e):
            return
        logger.error(f"[{loc_name}] 获取 UGA 加速配置列表失败: {e}")

    # 第二步：删除 UPath 加速线路
    try:
        resp = client.pathx().describe_upath()
        upath_items = resp.get('UPathSet', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(upath_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        upath_ids = [u['UPathId'] for u in filter_by_create_time(upath_items, start_ts, end_ts) if 'UPathId' in u]

        def _delete_upath(upathid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 UPath 加速线路: {upathid}...")
                client.pathx().delete_upath({'UPathId': upathid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 UPath 加速线路: {upathid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除 UPath 加速线路 {upathid} 失败: {e}")

        _for_each_concurrent(upath_ids, _delete_upath, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if _is_service_unavailable(e):
            return
        logger.error(f"[{loc_name}] 获取 UPath 加速线路列表失败: {e}")

    # 第三步：删除 PathX SSL 证书
    try:
        resp = client.pathx().describe_path_xssl({'Limit': 400})
        ssl_items = resp.get('DataSet', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(ssl_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        ssl_ids = [s['SSLId'] for s in filter_by_create_time(ssl_items, start_ts, end_ts) if 'SSLId' in s]

        def _delete_ssl(sslid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 PathX SSL 证书: {sslid}...")
                client.pathx().delete_path_xssl({'SSLId': sslid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 PathX SSL 证书: {sslid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除 PathX SSL 证书 {sslid} 失败: {e}")

        _for_each_concurrent(ssl_ids, _delete_ssl, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if _is_service_unavailable(e):
            return
        logger.error(f"[{loc_name}] 获取 PathX SSL 证书列表失败: {e}")

    # 第四步：删除 UGA3 实例
    try:
        resp = client.pathx().describe_uga_3instance({'Limit': 1000})
        uga3_items = resp.get('ForwardInstanceInfos', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(uga3_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        uga3_ids = [u['InstanceId'] for u in filter_by_create_time(uga3_items, start_ts, end_ts) if 'InstanceId' in u]

        def _delete_uga3(iid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 UGA3 实例: {iid}...")
                client.pathx().delete_uga_3instance({'InstanceId': iid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 UGA3 实例: {iid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除 UGA3 实例 {iid} 失败: {e}")

        _for_each_concurrent(uga3_ids, _delete_uga3, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if _is_service_unavailable(e):
            return
        logger.error(f"[{loc_name}] 获取 UGA3 实例列表失败: {e}")


def delete_global_sshs(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 GlobalSSH 实例"""
    try:
        resp = client.pathx().describe_global_ssh_instance()
        ssh_items = resp.get('InstanceSet', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(ssh_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        ssh_ids = [s['InstanceId'] for s in filter_by_create_time(ssh_items, start_ts, end_ts) if 'InstanceId' in s]

        def _delete_one(iid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 GlobalSSH 实例: {iid}...")
                client.pathx().delete_global_ssh_instance({'InstanceId': iid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 GlobalSSH 实例: {iid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除 GlobalSSH 实例 {iid} 失败: {e}")

        _for_each_concurrent(ssh_ids, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取 GlobalSSH 实例列表失败: {e}")


def delete_global_rdps(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 GlobalRDP 实例（SDK 未封装，使用 invoke 调用 API）"""
    try:
        resp = client.pathx().invoke('DescribeGlobalRDPInstance', {'ProjectId': project_id})
        rdp_items = resp.get('InstanceSet', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(rdp_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        rdp_ids = [r['InstanceId'] for r in filter_by_create_time(rdp_items, start_ts, end_ts) if 'InstanceId' in r]

        def _delete_one(iid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 GlobalRDP 实例: {iid}...")
                client.pathx().invoke('DeleteGlobalRDPInstance', {'ProjectId': project_id, 'InstanceId': iid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 GlobalRDP 实例: {iid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除 GlobalRDP 实例 {iid} 失败: {e}")

        _for_each_concurrent(rdp_ids, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取 GlobalRDP 实例列表失败: {e}")


def delete_eips(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 EIP 弹性IP - 先解绑再删除"""
    try:
        resp = client.unet().describe_eip()
        eip_items = resp.get('EIPSet', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(eip_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        eips = filter_by_create_time(eip_items, start_ts, end_ts)

        def _delete_one(eip):
            eipid = eip.get('EIPId')
            if not eipid:
                return
            try:
                # 检查 EIP 绑定关系
                resource = eip.get('Resource', {})
                resource_type = resource.get('ResourceType')
                resource_id = resource.get('ResourceId') or resource.get('ResourceID')
                status = eip.get('Status')

                if resource_type and status == 'used':
                    logger.info(f"[{loc_name}] 项目: {project_id} EIP {eipid} 绑定到 {resource_type} (ResourceId: {resource_id})，正在解绑...")
                    try:
                        # 如果eip未绑定任何资源，则使用ResourceId为空进行解绑
                        if resource_id:
                            client.unet().un_bind_eip({
                                'EIPId': eipid,
                                'ResourceType': resource_type,
                                'ResourceId': resource_id
                            })
                        else:
                            client.unet().un_bind_eip({
                                'EIPId': eipid,
                                'ResourceType': resource_type,
                                'ResourceId': ''
                                })
                        time.sleep(2)
                        logger.info(f"[{loc_name}] 项目: {project_id} EIP {eipid} 解绑成功")
                    except Exception as e:
                        logger.warning(f"[{loc_name}] 项目: {project_id} EIP {eipid} 解绑失败: {e}")
                        return

                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 EIP: {eipid}...")
                client.unet().release_eip({'EIPId': eipid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 EIP: {eipid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除EIP {eipid} 失败: {e}")

        _for_each_concurrent(eips, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取EIP列表失败: {e}")


def delete_uwans(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 UWAN 资源 - CE网关和POPGW虚拟路由器"""
    # 第一步：删除 CE 网关
    try:
        resp = client.uwsc().invoke('DescribeCEGateway', {'Backend': 'UWSC'})
        ce_items = resp.get('VPNInfos') or []
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(ce_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        ce_gateways = [vpn.get('VPNId') for vpn in filter_by_create_time(ce_items, start_ts, end_ts) if vpn.get('VPNId')]

        if ce_gateways:
            logger.info(f"[{loc_name}] 项目: {project_id} 找到 {len(ce_gateways)} 个 CE 网关: {ce_gateways}")

            def _delete_ce(vpnid):
                try:
                    logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 CE 网关: {vpnid}...")
                    client.uwsc().invoke('DeleteCEGateway', {'VPNId': vpnid, 'Backend': 'UWSC'})
                    time.sleep(1)
                    logger.info(f"[{loc_name}] 项目: {project_id} 删除 CE 网关: {vpnid} 成功")
                except Exception as e:
                    logger.error(f"[{loc_name}] 删除CE网关 {vpnid} 失败: {e}")

            _for_each_concurrent(ce_gateways, _delete_ce, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取CE网关列表失败: {e}")

    # 第二步：删除 POPGW 虚拟路由器
    try:
        resp = client.uwsc().invoke('DescribePOPGW', {'Backend': 'UWSC'})
        popgw_items = resp.get('POPGWInfos') or []
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(popgw_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        popgws = [pg.get('PopGwId') for pg in filter_by_create_time(popgw_items, start_ts, end_ts) if pg.get('PopGwId')]

        if popgws:
            logger.info(f"[{loc_name}] 项目: {project_id} 找到 {len(popgws)} 个 POPGW: {popgws}")

            def _delete_popgw(popgwid):
                try:
                    logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 POPGW: {popgwid}...")
                    client.uwsc().invoke('DeletePOPGW', {'PopGwId': popgwid, 'Backend': 'UWSC'})
                    time.sleep(1)
                    logger.info(f"[{loc_name}] 项目: {project_id} 删除 POPGW: {popgwid} 成功")
                except Exception as e:
                    logger.error(f"[{loc_name}] 删除POPGW {popgwid} 失败: {e}")

            _for_each_concurrent(popgws, _delete_popgw, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取POPGW列表失败: {e}")


def delete_ipsecvpns(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 IPSecVPN 资源 - 隧道、VPN网关和客户VPN网关"""
    # 第一步：删除 VPN 隧道（隧道依附于 VPN 网关，须先删除）
    try:
        resp = client.ipsecvpn().describe_vpn_tunnel()
        tunnel_items = resp.get('DataSet') or []
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(tunnel_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        tunnels = [t['VPNTunnelId'] for t in filter_by_create_time(tunnel_items, start_ts, end_ts) if 'VPNTunnelId' in t]

        if tunnels:
            logger.info(f"[{loc_name}] 项目: {project_id} 找到 {len(tunnels)} 条 VPN 隧道: {tunnels}")

            def _delete_tunnel(tunnelid):
                try:
                    logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 VPN 隧道: {tunnelid}...")
                    client.ipsecvpn().delete_vpn_tunnel({'VPNTunnelId': tunnelid})
                    time.sleep(1)
                    logger.info(f"[{loc_name}] 项目: {project_id} 删除 VPN 隧道: {tunnelid} 成功")
                except Exception as e:
                    logger.error(f"[{loc_name}] 删除VPN隧道 {tunnelid} 失败: {e}")

            _for_each_concurrent(tunnels, _delete_tunnel, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取VPN隧道列表失败: {e}")

    # 第二步：删除 VPN 网关（顺带解绑并释放绑定的 EIP）
    try:
        resp = client.ipsecvpn().describe_vpn_gateway()
        gateway_items = resp.get('DataSet') or []
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(gateway_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        gateways = [g['VPNGatewayId'] for g in filter_by_create_time(gateway_items, start_ts, end_ts) if 'VPNGatewayId' in g]

        if gateways:
            logger.info(f"[{loc_name}] 项目: {project_id} 找到 {len(gateways)} 个 VPN 网关: {gateways}")

            def _delete_gateway(gwid):
                try:
                    logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 VPN 网关: {gwid}...")
                    client.ipsecvpn().delete_vpn_gateway({'VPNGatewayId': gwid, 'ReleaseEip': True})
                    time.sleep(1)
                    logger.info(f"[{loc_name}] 项目: {project_id} 删除 VPN 网关: {gwid} 成功")
                except Exception as e:
                    logger.error(f"[{loc_name}] 删除VPN网关 {gwid} 失败: {e}")

            _for_each_concurrent(gateways, _delete_gateway, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取VPN网关列表失败: {e}")

    # 第三步：删除客户 VPN 网关
    try:
        resp = client.ipsecvpn().describe_remote_vpn_gateway()
        remote_items = resp.get('DataSet') or []
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(remote_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        remote_gateways = [g['RemoteVPNGatewayId'] for g in filter_by_create_time(remote_items, start_ts, end_ts) if 'RemoteVPNGatewayId' in g]

        if remote_gateways:
            logger.info(f"[{loc_name}] 项目: {project_id} 找到 {len(remote_gateways)} 个客户 VPN 网关: {remote_gateways}")

            def _delete_remote(rgwid):
                try:
                    logger.info(f"[{loc_name}] 项目: {project_id} 正在删除客户 VPN 网关: {rgwid}...")
                    client.ipsecvpn().delete_remote_vpn_gateway({'RemoteVPNGatewayId': rgwid})
                    time.sleep(1)
                    logger.info(f"[{loc_name}] 项目: {project_id} 删除客户 VPN 网关: {rgwid} 成功")
                except Exception as e:
                    logger.error(f"[{loc_name}] 删除客户VPN网关 {rgwid} 失败: {e}")

            _for_each_concurrent(remote_gateways, _delete_remote, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取客户VPN网关列表失败: {e}")


def delete_secgroups(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除安全组"""
    try:
        resp = client.vpc().describe_sec_group()
        secgroup_items = resp.get("DataSet", [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(secgroup_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        secgroups = [sg['SecGroupId'] for sg in filter_by_create_time(secgroup_items, start_ts, end_ts) if 'SecGroupId' in sg]

        def _delete_one(sgid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除安全组: {sgid}...")
                client.vpc().delete_sec_group({'SecGroupId': [sgid]})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除安全组: {sgid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除安全组 {sgid} 失败: {e}")

        _for_each_concurrent(secgroups, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取安全组列表失败: {e}")


# 默认防火墙名称（不允许删除，以 name 字段作为唯一标识跳过）
DEFAULT_FIREWALL_NAMES = {"Web服务器推荐(22，3389，80，443)", "非Web服务器推荐(22，3389)"}


def delete_firewalls(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除防火墙 - 跳过默认防火墙（以 name 唯一标识判定，不允许删除）"""
    try:
        resp = client.unet().describe_firewall({'Limit': 10000000})
        fw_items = resp.get("DataSet", [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(fw_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        fws = filter_by_create_time(fw_items, start_ts, end_ts)

        def _delete_one(fw):
            fwid = fw.get('FWId')
            if not fwid:
                return
            name = fw.get('Name') or ''
            if name in DEFAULT_FIREWALL_NAMES:
                # 默认防火墙不允许删除：静默跳过，不打印
                return
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除防火墙: {fwid} ({name})...")
                client.unet().delete_firewall({'FWId': fwid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除防火墙: {fwid} ({name}) 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除防火墙 {fwid} 失败: {e}")

        _for_each_concurrent(fws, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取防火墙列表失败: {e}")


def delete_acls(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除网络 ACL - 先解除子网绑定再删除"""
    try:
        resp = client.vpc().describe_network_acl()
        # API 返回的是 AclList 而不是 DataSet
        acl_items = resp.get("AclList", [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(acl_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        acls = filter_by_create_time(acl_items, start_ts, end_ts)

        def _delete_one(acl):
            aclid = acl.get('AclId')
            if not aclid:
                return
            try:
                # 先解除关联的子网绑定
                associations = acl.get('Associations', [])
                if associations:
                    for assoc in associations:
                        subnet_id = assoc.get('SubnetworkId')
                        assoc_id = assoc.get('AssociationId')
                        if subnet_id:
                            try:
                                logger.info(f"[{loc_name}] 项目: {project_id} 正在解除 ACL {aclid} 与子网 {subnet_id} 的绑定...")
                                # 使用 SubnetworkId 解除绑定
                                client.vpc().delete_network_acl_association({
                                    'AclId': aclid,
                                    'SubnetworkId': subnet_id
                                })
                                time.sleep(1)
                                logger.info(f"[{loc_name}] 项目: {project_id} 解除 ACL {aclid} 与子网 {subnet_id} 绑定成功")
                            except Exception as e:
                                logger.warning(f"[{loc_name}] 解除 ACL {aclid} 与子网 {subnet_id} 绑定失败: {e}")

                # 删除 ACL - 使用 AclId 字段
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 ACL: {aclid}...")
                client.vpc().delete_network_acl({'AclId': aclid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 ACL: {aclid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除ACL {aclid} 失败: {e}")

        _for_each_concurrent(acls, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取ACL列表失败: {e}")


def delete_ipv6gws(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 IPv6 网关 - 先释放网关下的 IPv6 公网带宽再删除网关"""
    try:
        resp = _ipv6gw_json_describe(client, "DescribeIpv6Gateways", {"Limit": 100})
        gw_items = resp.get('Ipv6GatewayInfos', [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(gw_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        gw_ids = [g['Ipv6GatewayId'] for g in filter_by_create_time(gw_items, start_ts, end_ts) if 'Ipv6GatewayId' in g]

        # 第一步：释放网关下的 IPv6 公网带宽（依附于网关，须先释放）
        def _release_bw(gwid):
            try:
                attr_resp = _ipv6gw_json_describe(
                    client, "DescribeIpv6GatewayAttribute",
                    {"Ipv6GatewayId": gwid, "Limit": 100})
                addrs = attr_resp.get('Ipv6AddressInfos', [])
                bw_ids = [a['InternetBandwidthId'] for a in addrs if a.get('InternetBandwidthId')]
                if bw_ids:
                    for bwid in bw_ids:
                        if _stopped(stop_event):
                            return
                        try:
                            logger.info(f"[{loc_name}] 项目: {project_id} IPv6 网关 {gwid} 正在释放公网带宽: {bwid}...")
                            client.ipv6gw().delete_ipv_6internet_bandwidth({'InternetBandwidthId': bwid})
                            time.sleep(1)
                            logger.info(f"[{loc_name}] 项目: {project_id} IPv6 网关 {gwid} 释放公网带宽: {bwid} 成功")
                        except Exception as e:
                            logger.warning(f"[{loc_name}] 项目: {project_id} IPv6 网关 {gwid} 释放公网带宽 {bwid} 失败: {e}")
                else:
                    logger.info(f"[{loc_name}] 项目: {project_id} IPv6 网关 {gwid} 没有公网带宽")
            except Exception as e:
                logger.error(f"[{loc_name}] 项目: {project_id} 获取 IPv6 网关 {gwid} 详情失败: {e}")

        _for_each_concurrent(gw_ids, _release_bw, stop_event, item_limit)

        # 第二步：删除 IPv6 网关
        def _delete_gw(gwid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 IPv6 网关: {gwid}...")
                client.ipv6gw().delete_ipv_6gateway({'Ipv6GatewayId': gwid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 IPv6 网关: {gwid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除 IPv6 网关 {gwid} 失败: {e}")

        _for_each_concurrent(gw_ids, _delete_gw, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取 IPv6 网关列表失败: {e}")


def delete_app_repos(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除应用仓库加速实例（UAAA）。实例绑定 VPC，须在 VPC 之前删除。"""
    try:
        resp = client.uaaa().describe_app_repo()
        items = resp.get("DataSet", [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        app_repos = [it['InstanceId'] for it in filter_by_create_time(items, start_ts, end_ts) if 'InstanceId' in it]

        def _delete_one(iid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除应用仓库加速实例: {iid}...")
                client.uaaa().delete_app_repo({'InstanceId': iid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除应用仓库加速实例: {iid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除应用仓库加速实例 {iid} 失败: {e}")

        _for_each_concurrent(app_repos, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取应用仓库加速实例列表失败: {e}")


def delete_subnets(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除子网（先释放子网关联的内网 VIP）"""
    try:
        resp = client.vpc().describe_subnet()
        subnet_items = resp.get("DataSet", [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(subnet_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        subnets = filter_by_create_time(subnet_items, start_ts, end_ts)
        subnet_ids = [subnet['SubnetId'] for subnet in subnets if 'SubnetId' in subnet]
        matched_subnet_ids = set(subnet_ids)

        # 第一步：查询并释放内网 VIP（VIP 依附于子网，须先释放才能删除子网）
        vpc_ids = {subnet.get('VPCId') for subnet in subnets if 'VPCId' in subnet}

        def _release_vips(vpcid):
            try:
                vip_resp = client.vpc().describe_vip({'VPCId': vpcid})
                vips = vip_resp.get('VIPSet', [])
                if start_ts is not None or end_ts is not None:
                    vip_ids = [vip['VIPId'] for vip in vips if 'VIPId' in vip and vip.get('SubnetId') in matched_subnet_ids]
                else:
                    vip_ids = [vip['VIPId'] for vip in vips if 'VIPId' in vip]
                for vipid in vip_ids:
                    if _stopped(stop_event):
                        return
                    try:
                        logger.info(f"[{loc_name}] 项目: {project_id} 正在释放内网 VIP: {vipid}...")
                        client.vpc().release_vip({'VIPId': vipid})
                        time.sleep(1)
                        logger.info(f"[{loc_name}] 项目: {project_id} 释放内网 VIP: {vipid} 成功")
                    except Exception as e:
                        logger.warning(f"[{loc_name}] 释放内网 VIP {vipid} 失败: {e}")
            except Exception as e:
                logger.error(f"[{loc_name}] 获取 VPC {vpcid} 内网 VIP 列表失败: {e}")

        _for_each_concurrent(sorted(vpc_ids), _release_vips, stop_event, item_limit)

        # 第二步：删除子网
        def _delete_subnet(subnetid):
            try:
                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除子网: {subnetid}...")
                client.vpc().delete_subnet({'SubnetId': subnetid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除子网: {subnetid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除子网 {subnetid} 失败: {e}")

        _for_each_concurrent(subnet_ids, _delete_subnet, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取子网列表失败: {e}")


def delete_vpcs(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1):
    """删除 VPC"""
    try:
        resp = client.vpc().describe_vpc()
        vpc_items = resp.get("DataSet", [])
        if start_ts is not None or end_ts is not None:
            n = count_unknown_create_time(vpc_items)
            if n:
                logger.warning(f"[{loc_name}] 项目:{project_id} 有 {n} 项无法按时间判定，已纳入删除范围")
        vpcs = [vpc['VPCId'] for vpc in filter_by_create_time(vpc_items, start_ts, end_ts) if 'VPCId' in vpc]

        def _delete_one(vpcid):
            try:
                # 先删除 VPC 互通
                try:
                    intercom_resp = client.vpc().describe_vpc_intercom({"VPCId": vpcid})
                    intercom_vpcs = [vpc['VPCId'] for vpc in intercom_resp.get("DataSet", []) if 'VPCId' in vpc]
                    for intercom_vpc in intercom_vpcs:
                        logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 VPC 互通: {vpcid} <-> {intercom_vpc}...")
                        client.vpc().delete_vpc_intercom({"VPCId": vpcid, "DstVPCId": intercom_vpc})
                        time.sleep(1)
                except Exception as e:
                    logger.warning(f"[{loc_name}] 获取/删除VPC互通失败: {e}")

                logger.info(f"[{loc_name}] 项目: {project_id} 正在删除 VPC: {vpcid}...")
                client.vpc().delete_vpc({'VPCId': vpcid})
                time.sleep(1)
                logger.info(f"[{loc_name}] 项目: {project_id} 删除 VPC: {vpcid} 成功")
            except Exception as e:
                logger.error(f"[{loc_name}] 删除VPC {vpcid} 失败: {e}")

        _for_each_concurrent(vpcs, _delete_one, stop_event, item_limit)
    except Exception as e:
        # 服务未部署（150）：静默跳过，不打印
        if not _is_service_unavailable(e):
            logger.error(f"[{loc_name}] 获取VPC列表失败: {e}")


# 删除操作列表（模块级别，供 GUI 工具引用）
DELETE_OPERATIONS = [
    ("UHost", delete_uhosts),
    ("UDisk", delete_udisks),
    ("NATGW", delete_natgws),
    ("UNI", delete_unis),
    ("ALB", delete_albs),
    ("NLB", delete_nlbs),
    ("EIP", delete_eips),
    ("UGN", delete_ugns),
    ("PathX", delete_pathx),
    ("GlobalSSH", delete_global_sshs),
    ("GlobalRDP", delete_global_rdps),
    ("UWAN", delete_uwans),
    ("IPSecVPN", delete_ipsecvpns),
    ("SecurityGroup", delete_secgroups),
    ("Firewall", delete_firewalls),
    ("ACL", delete_acls),
    ("IPv6GW", delete_ipv6gws),
    ("UAAA", delete_app_repos),
    ("Subnet", delete_subnets),
    ("VPC", delete_vpcs),
]


def main():
    """主函数"""
    info_log_file, error_log_file = setup_file_logging()

    projects_config = _load_projects_config()

    # 加载区域配置（统一从项目根目录 region/ 读取，数组格式）
    sdk_dir = os.path.dirname(os.path.abspath(__file__))
    region_file = os.path.join(sdk_dir, "..", "region", "region.json")
    with open(region_file, "r", encoding="utf-8") as f:
        region_list = json.load(f)

    logger.info("=" * 60)
    logger.info("开始批量删除资源")
    logger.info("=" * 60)

    for item in region_list:
        loc_name = item.get("LocalName")
        region = item.get("Region")
        zone = item.get("Zone")
        logger.info(f"\n处理区域: {loc_name} ({region})")

        for config in projects_config:
            projects = config["project_ids"]
            public_key = config["public_key"]
            private_key = config["private_key"]

            for project_id in projects:
                client = get_client(region, project_id, public_key, private_key)

                for resource_name, delete_func in DELETE_OPERATIONS:
                    try:
                        delete_func(client, loc_name, region, zone, project_id)
                    except Exception as e:
                        logger.error(f"[{loc_name}] 处理 {resource_name} 时发生错误: {e}")
                        continue

    logger.info("\n" + "=" * 60)
    logger.info("批量删除资源完成")
    logger.info(f"Info 日志文件: {info_log_file}")
    logger.info(f"Error 日志文件: {error_log_file}")
    logger.info("=" * 60)


if __name__ == "__main__":
    main()
