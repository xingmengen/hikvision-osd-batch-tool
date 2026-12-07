import concurrent.futures
import csv
import ipaddress
import json
import queue
import re
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, font, messagebox, scrolledtext, ttk

APP_NAME = "海康摄像机 OSD 名称批量查询工具"
VERSION = "1.5"
BASE = Path(__file__).resolve().parent
DEFAULT_IP_FILE = BASE / "IP清单.txt"
DEVICE_INFO = "/ISAPI/System/deviceInfo"
ENDPOINTS = {
    "video_input": "/ISAPI/System/Video/inputs/channels/1",
    "stream": "/ISAPI/Streaming/channels/101",
    "overlay_video": "/ISAPI/System/Video/inputs/channels/1/overlays",
}
ENDPOINT_LABELS = {
    "device_info": "设备信息",
    "video_input": "视频输入名称",
    "stream": "流媒体通道名称",
    "overlay_video": "OSD显示开关",
}
CAMERA_PREFIXES = ("DS-2CD", "DS-2DE", "DS-2DF", "DS-2PT", "DS-2XS", "DS-2XE", "DS-2XC", "DS-IPC", "IDS-2CD", "IDS-2DE", "IDS-2DF")
NON_CAMERA_PREFIXES = ("DS-3E", "DS-76", "DS-77", "DS-78", "DS-79", "DS-86", "DS-96", "IVMS-")
CAMERA_TYPES = ("camera", "dome")
NON_CAMERA_TYPES = ("switch", "nvr", "dvr", "platform", "storage", "encoder", "decoder")
MAX_TARGETS = 1024
IP_TOKEN = r"(?:\d{1,3}\.){3}\d{1,3}"
IP_PATTERN = re.compile(r"(?<![\d.])" + IP_TOKEN + r"(?![\d.])")
RANGE_PATTERN = re.compile(
    rf"(?<![\d.])(?P<start>{IP_TOKEN})\s*-\s*(?P<end>{IP_TOKEN}|\d{{1,3}})(?![\d.])"
)
CIDR_PATTERN = re.compile(
    rf"(?<![\d.])(?P<network>{IP_TOKEN})/(?P<prefix>\d{{1,3}})(?![\d/])"
)


def allowed_ip(ip):
    return not (ip.is_multicast or ip.is_loopback or ip.is_unspecified)


def parse_ip_input(text):
    found = []
    errors = []
    spans = []

    for match in CIDR_PATTERN.finditer(text):
        token = match.group(0)
        spans.append(match.span())
        try:
            network = ipaddress.ip_network(token, strict=False)
            if network.num_addresses > MAX_TARGETS + 2:
                errors.append(f"网段 {token} 超过单次 {MAX_TARGETS} 个地址的上限")
                continue
            hosts = list(network.hosts())
            if len(hosts) > MAX_TARGETS:
                errors.append(f"网段 {token} 超过单次 {MAX_TARGETS} 个地址的上限")
                continue
            for index, ip in enumerate(hosts):
                if allowed_ip(ip):
                    found.append((match.start(), index, str(ip)))
        except ValueError:
            errors.append(f"无效网段：{token}")

    for match in RANGE_PATTERN.finditer(text):
        token = match.group(0)
        spans.append(match.span())
        try:
            start_ip = ipaddress.IPv4Address(match.group("start"))
            end_text = match.group("end")
            if "." in end_text:
                end_ip = ipaddress.IPv4Address(end_text)
            else:
                last = int(end_text)
                if last > 255:
                    raise ValueError
                prefix = str(start_ip).rsplit(".", 1)[0]
                end_ip = ipaddress.IPv4Address(f"{prefix}.{last}")
        except ValueError:
            errors.append(f"无效 IP 范围：{token}")
            continue
        count = int(end_ip) - int(start_ip) + 1
        if count <= 0:
            errors.append(f"结束地址小于起始地址：{token}")
            continue
        if count > MAX_TARGETS:
            errors.append(f"范围 {token} 超过单次 {MAX_TARGETS} 个地址的上限")
            continue
        for index in range(count):
            ip = ipaddress.IPv4Address(int(start_ip) + index)
            if allowed_ip(ip):
                found.append((match.start(), index, str(ip)))

    masked = list(text)
    for start, end in spans:
        masked[start:end] = " " * (end - start)
    for match in IP_PATTERN.finditer("".join(masked)):
        try:
            ip = ipaddress.IPv4Address(match.group(0))
        except ipaddress.AddressValueError:
            continue
        if allowed_ip(ip):
            found.append((match.start(), 0, str(ip)))

    result = []
    seen = set()
    for _, _, value in sorted(found):
        if value not in seen:
            seen.add(value)
            result.append(value)
    if len(result) > MAX_TARGETS:
        errors.append(f"展开后共 {len(result)} 个地址，超过单次 {MAX_TARGETS} 个地址的上限")
    return result, errors


def extract_ips(text):
    return parse_ip_input(text)[0]


def local(tag):
    return tag.rsplit("}", 1)[-1]


def flatten_xml(data):
    root = ET.fromstring(data)
    items = []

    def walk(elem, path=""):
        current = path + "/" + local(elem.tag)
        text = (elem.text or "").strip()
        if text and len(list(elem)) == 0:
            items.append({"path": current, "value": text})
        for child in elem:
            walk(child, current)

    walk(root)
    return items


def first_value(response, path):
    return next((e["value"] for e in response.get("elements", []) if e["path"] == path), "")


def first_any(response, paths):
    for path in paths:
        value = first_value(response, path)
        if value:
            return value
    return ""


def response_detail(response):
    status = response.get("status", "连接错误")
    sub_status = first_value(response, "/ResponseStatus/subStatusCode")
    status_string = first_value(response, "/ResponseStatus/statusString")
    detail = str(status)
    if sub_status:
        detail += f" {sub_status}"
    if status_string:
        detail += f" ({status_string})"
    return detail


def is_not_support(response):
    sub_status = first_value(response, "/ResponseStatus/subStatusCode").lower().replace(" ", "")
    return response.get("status") == 404 or sub_status in ("notsupport", "notsupported")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def make_response(status, body):
    item = {"status": status}
    if body.strip():
        try:
            item["elements"] = flatten_xml(body)
        except ET.ParseError as exc:
            if status == 200:
                item["parse_error"] = str(exc)
    return item


def fetch(opener, url, timeout):
    request = urllib.request.Request(url, method="GET", headers={
        "Accept": "application/xml, text/xml;q=0.9, */*;q=0.1",
        "User-Agent": "Hikvision-OSD-ReadOnly-Tool/1.5",
        "Connection": "close",
    })
    try:
        with opener.open(request, timeout=timeout) as response:
            return make_response(response.status, response.read(2000000))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(65536)
        except Exception:
            body = b""
        item = make_response(exc.code, body)
        challenge = exc.headers.get("WWW-Authenticate", "") if exc.headers else ""
        if challenge:
            item["auth_scheme"] = challenge.split(" ", 1)[0]
        return item
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def new_result(ip):
    return {
        "ip": ip,
        "model": "",
        "device_type": "",
        "device_name": "",
        "firmware": "",
        "video_input_name": "",
        "stream_name": "",
        "osd_name": "",
        "name_match": "",
        "osd_display": "未读取到显示开关",
        "query_status": "",
        "statuses": {},
        "diagnostics": {},
        "auth_failure": False,
        "password_index": "",
        "auth_attempts": 0,
        "note": "",
        "query_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def record_response(result, responses, key, response):
    responses[key] = response
    result["statuses"][key] = response.get("status", "连接错误")
    result["diagnostics"][key] = response_detail(response)


def populate_identity(result, response):
    result["model"] = first_any(response, ("/DeviceInfo/model", "/Device/model"))
    result["device_type"] = first_any(response, ("/DeviceInfo/deviceType", "/Device/deviceType"))
    result["device_name"] = first_any(response, ("/DeviceInfo/deviceName", "/Device/deviceName"))
    result["firmware"] = first_any(response, ("/DeviceInfo/firmwareVersion", "/Device/firmwareVersion"))


def classify_device(model, device_type):
    model_upper = model.strip().upper()
    type_lower = device_type.strip().lower()
    if any(value in type_lower for value in NON_CAMERA_TYPES) or model_upper.startswith(NON_CAMERA_PREFIXES):
        return False
    if any(value in type_lower for value in CAMERA_TYPES) or model_upper.startswith(CAMERA_PREFIXES):
        return True
    return None


def interpret(ip, responses, result=None):
    result = result or new_result(ip)
    result["statuses"] = {k: v.get("status", "连接错误") for k, v in responses.items()}
    result["diagnostics"] = {k: response_detail(v) for k, v in responses.items()}
    result["video_input_name"] = first_value(responses.get("video_input", {}), "/VideoInputChannel/name")
    result["stream_name"] = first_value(responses.get("stream", {}), "/StreamingChannel/channelName")
    video_name = result["video_input_name"]
    stream_name = result["stream_name"]
    if video_name and stream_name:
        if video_name == stream_name:
            result["osd_name"] = video_name
            result["name_match"] = "双接口一致"
        else:
            result["name_match"] = "字段不一致，待人工确认"
            result["note"] = "两个名称字段不同，未自动选定 OSD 名称"
    elif video_name:
        result["osd_name"] = video_name
        result["name_match"] = "仅视频输入接口返回"
    elif stream_name:
        result["osd_name"] = stream_name
        result["name_match"] = "仅流媒体接口返回"
    else:
        result["name_match"] = "未返回名称"

    overlay = responses.get("overlay_video", {})
    flags = [e["value"].lower() for e in overlay.get("elements", [])
             if "channelnameoverlay" in e["path"].lower()
             and e["path"].rsplit("/", 1)[-1].lower() == "enabled"]
    if flags:
        result["osd_display"] = "已启用通道名称显示" if flags[0] == "true" else "未启用通道名称显示"
    elif is_not_support(overlay):
        result["osd_display"] = "接口不支持"
    elif overlay.get("status") == 403:
        result["osd_display"] = "显示开关无读取权限"
    elif "error" in overlay:
        result["osd_display"] = "显示开关查询失败"

    all_unsupported = all(is_not_support(responses.get(key, {})) for key in ENDPOINTS)
    if result["name_match"] == "字段不一致，待人工确认":
        result["query_status"] = "待人工确认"
    elif result["osd_name"] and all(responses.get(k, {}).get("status") == 200 for k in ENDPOINTS):
        result["query_status"] = "成功"
    elif result["osd_name"]:
        result["query_status"] = "部分成功"
    elif all_unsupported:
        result["query_status"] = "接口不支持"
        result["name_match"] = "接口均不支持"
    else:
        result["query_status"] = "未读取到名称"

    details = []
    for key in ENDPOINTS:
        response = responses.get(key, {})
        label = ENDPOINT_LABELS[key]
        if "error" in response:
            details.append(f"{label}：{response['error']}")
        elif response.get("status") != 200:
            details.append(f"{label}：{response_detail(response)}")
        if "parse_error" in response:
            details.append(f"{label}：HTTP 200 但 XML 解析失败")
    if all_unsupported:
        details.append("三个摄像机接口均返回不支持；请核对设备类型或固件能力")
    if details:
        result["note"] = "；".join(filter(None, [result["note"]] + details))
    return result


def normalize_passwords(passwords):
    if not passwords:
        values = []
    elif isinstance(passwords, str):
        values = [passwords]
    else:
        values = list(passwords)
    candidates = []
    for password in values:
        if isinstance(password, str) and password and password not in candidates:
            candidates.append(password)
    return candidates


def read_one_attempt(ip, username, password, timeout, fetcher):
    base = f"http://{ip}"
    result = new_result(ip)
    fetcher = fetcher or fetch
    try:
        manager = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        manager.add_password(None, base, username, password)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirect,
            urllib.request.HTTPDigestAuthHandler(manager),
        )
        responses = {}
        info = fetcher(opener, base + DEVICE_INFO, timeout)
        record_response(result, responses, "device_info", info)
        status = info.get("status")
        info_unavailable = is_not_support(info)
        if "error" in info:
            result.update(query_status="连接失败", name_match="未查询", osd_display="未查询", note=f"设备信息接口连接失败：{info['error']}")
            return result
        if status == 401:
            scheme = info.get("auth_scheme", "")
            note = "设备信息接口返回401，认证失败；未继续请求其他接口"
            if scheme and scheme.lower() != "digest":
                note += f"；设备提供 {scheme} 认证，工具未自动降级认证方式"
            result.update(query_status="认证失败", name_match="未查询", osd_display="未查询", note=note)
            result["auth_failure"] = True
            return result
        if status in (301, 302, 307, 308):
            result.update(query_status="需要HTTPS", name_match="未查询", osd_display="未查询", note="设备要求重定向，可能强制使用HTTPS；为避免凭据被转发，已停止查询")
            return result
        if status in (423, 429):
            result.update(query_status="设备锁定或限流", name_match="未查询", osd_display="未查询", note=f"设备信息接口返回{status}；请稍后查询，不要反复尝试")
            return result
        if status == 403 and not info_unavailable:
            result.update(query_status="无权限", name_match="未查询", osd_display="未查询", note="设备信息接口返回403，无法读取设备身份；未继续请求摄像机接口")
            return result
        if status == 200:
            if "parse_error" in info:
                result.update(query_status="无法识别设备", name_match="未查询", osd_display="未查询", note="设备信息接口返回HTTP 200，但内容不是可识别的ISAPI XML；未继续查询")
                return result
            populate_identity(result, info)
            if not any((result["model"], result["device_type"], result["device_name"])):
                result.update(query_status="无法识别设备", name_match="未查询", osd_display="未查询", note="设备信息接口未返回型号、类型或设备名称；未继续查询")
                return result
            camera = classify_device(result["model"], result["device_type"])
            if camera is False:
                kind = result["device_type"] or "非摄像机"
                model = result["model"] or "未知型号"
                result.update(query_status="非摄像机", name_match="不适用", osd_display="不适用", note=f"识别为{kind}（{model}），没有摄像机OSD接口，已跳过后续查询")
                return result
            if camera is None:
                result["note"] = "设备类型未明确，将继续尝试摄像机接口"
        elif info_unavailable:
            result["device_type"] = "未识别"
            result["note"] = f"设备信息接口不可用（{response_detail(info)}），将继续尝试摄像机接口"
        else:
            result.update(query_status="设备识别失败", name_match="未查询", osd_display="未查询", note=f"设备信息接口返回{response_detail(info)}；未继续请求摄像机接口")
            return result

        for key, path in ENDPOINTS.items():
            response = fetcher(opener, base + path, timeout)
            record_response(result, responses, key, response)
        result = interpret(ip, responses, result)
        if info_unavailable and all(responses.get(key, {}).get("status") == 401 for key in ENDPOINTS):
            result.update(query_status="认证失败", name_match="未查询", osd_display="未查询",
                          note="设备信息接口不可用，三个摄像机接口均返回401，按认证失败处理")
            result["auth_failure"] = True
        return result
    except Exception as exc:
        result["query_status"] = "程序错误"
        result["name_match"] = "未查询"
        result["osd_display"] = "未查询"
        result["note"] = f"{type(exc).__name__}: {exc}"
        return result


def read_one(ip, username, passwords, timeout=7, fetcher=None):
    candidates = normalize_passwords(passwords)
    if not 1 <= len(candidates) <= 4:
        result = new_result(ip)
        result.update(query_status="凭据不完整", name_match="未查询", osd_display="未查询",
                      note="请提供1至4个不同的备选密码；未发起网络请求")
        return result
    result = new_result(ip)
    for index, password in enumerate(candidates, 1):
        result = read_one_attempt(ip, username, password, timeout, fetcher)
        result["auth_attempts"] = index
        if result["auth_failure"]:
            if index < len(candidates):
                continue
            result["note"] = f"已依次尝试 {index} 个候选密码，均认证失败；{result['note']}"
            return result
        result["password_index"] = index
        if index > 1:
            prefix = f"前 {index - 1} 个候选密码认证失败；本次使用第 {index} 个候选密码"
            result["note"] = "；".join(filter(None, [prefix, result["note"]]))
        return result
    return result


def csv_safe(value):
    text = "" if value is None else str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def write_csv(path, results):
    fields = [
        ("IP地址", "ip"),
        ("设备型号", "model"),
        ("设备类型", "device_type"),
        ("设备名称", "device_name"),
        ("固件版本", "firmware"),
        ("使用候选密码序号", "password_index"),
        ("已尝试密码数", "auth_attempts"),
        ("OSD摄像机名称", "osd_name"),
        ("OSD显示状态", "osd_display"),
        ("视频输入通道名称", "video_input_name"),
        ("流媒体通道名称", "stream_name"),
        ("名称一致性", "name_match"),
        ("查询状态", "query_status"),
        ("设备信息接口状态", "device_info_status"),
        ("视频输入接口状态", "video_input_status"),
        ("流媒体接口状态", "stream_status"),
        ("OSD开关接口状态", "overlay_status"),
        ("备注", "note"),
        ("查询时间", "query_time"),
    ]
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow([title for title, _ in fields])
        for item in results:
            values = dict(item)
            values["device_info_status"] = item.get("diagnostics", {}).get("device_info", item.get("statuses", {}).get("device_info", ""))
            values["video_input_status"] = item.get("diagnostics", {}).get("video_input", item.get("statuses", {}).get("video_input", ""))
            values["stream_status"] = item.get("diagnostics", {}).get("stream", item.get("statuses", {}).get("stream", ""))
            values["overlay_status"] = item.get("diagnostics", {}).get("overlay_video", item.get("statuses", {}).get("overlay_video", ""))
            writer.writerow([csv_safe(values.get(key, "")) for _, key in fields])


def self_test():
    assert extract_ips("192.168.30.20, 192.168.30.20\n999.1.1.1 192.168.30.21") == ["192.168.30.20", "192.168.30.21"]
    assert extract_ips("172.16.55.4-7") == ["172.16.55.4", "172.16.55.5", "172.16.55.6", "172.16.55.7"]
    assert extract_ips("172.16.55.4-172.16.55.6") == ["172.16.55.4", "172.16.55.5", "172.16.55.6"]
    assert extract_ips("172.16.55.4/30") == ["172.16.55.5", "172.16.55.6"]
    assert len(extract_ips("172.16.55.0/24")) == 254
    mixed, errors = parse_ip_input("172.16.55.4-6；172.16.55.5,172.16.55.8")
    assert not errors and mixed == ["172.16.55.4", "172.16.55.5", "172.16.55.6", "172.16.55.8"]
    assert parse_ip_input("172.16.55.8-4")[1]
    assert parse_ip_input("172.16.55.0/16")[1]

    def identity(model="DS-2CD224ZQCV6-XSL", device_type="IPCamera"):
        return {"status": 200, "elements": [
            {"path": "/DeviceInfo/model", "value": model},
            {"path": "/DeviceInfo/deviceType", "value": device_type},
            {"path": "/DeviceInfo/deviceName", "value": model},
            {"path": "/DeviceInfo/firmwareVersion", "value": "V1.0"},
        ]}

    def unsupported():
        return {"status": 403, "elements": [
            {"path": "/ResponseStatus/statusString", "value": "Invalid Operation"},
            {"path": "/ResponseStatus/subStatusCode", "value": "notSupport"},
        ]}

    def denied():
        return {"status": 403, "elements": [
            {"path": "/ResponseStatus/statusString", "value": "Invalid Operation"},
            {"path": "/ResponseStatus/subStatusCode", "value": "noPermission"},
        ]}

    def camera_map(video_name="地下负二入口", stream_name="地下负二入口"):
        return {
            DEVICE_INFO: identity(),
            ENDPOINTS["video_input"]: {"status": 200, "elements": [{"path": "/VideoInputChannel/name", "value": video_name}]},
            ENDPOINTS["stream"]: {"status": 200, "elements": [{"path": "/StreamingChannel/channelName", "value": stream_name}]},
            ENDPOINTS["overlay_video"]: {"status": 200, "elements": [{"path": "/VideoOverlay/channelNameOverlay/enabled", "value": "true"}]},
        }

    def run_fake(mapping):
        calls = []

        def fake_fetch(opener, url, timeout):
            path = url[url.index("/ISAPI"):]
            calls.append(path)
            return mapping[path]

        item = read_one("192.168.30.6", "admin", "test-placeholder", fetcher=fake_fetch)
        return item, calls

    switch, calls = run_fake({DEVICE_INFO: identity("DS-3E1518P-S", "Switch")})
    assert switch["query_status"] == "非摄像机" and switch["model"] == "DS-3E1518P-S"
    assert len(calls) == 1 and not switch["auth_failure"]
    nvr, calls = run_fake({DEVICE_INFO: identity("DS-8616N-I16", "NVR")})
    assert nvr["query_status"] == "非摄像机" and len(calls) == 1
    auth, calls = run_fake({DEVICE_INFO: {"status": 401, "auth_scheme": "Digest"}})
    assert auth["query_status"] == "认证失败" and auth["auth_failure"] and len(calls) == 1
    permission, calls = run_fake({DEVICE_INFO: denied()})
    assert permission["query_status"] == "无权限" and not permission["auth_failure"] and len(calls) == 1
    redirect, calls = run_fake({DEVICE_INFO: {"status": 302}})
    assert redirect["query_status"] == "需要HTTPS" and len(calls) == 1
    locked, calls = run_fake({DEVICE_INFO: {"status": 423}})
    assert locked["query_status"] == "设备锁定或限流" and len(calls) == 1
    timeout, calls = run_fake({DEVICE_INFO: {"error": "TimeoutError: timed out"}})
    assert timeout["query_status"] == "连接失败" and len(calls) == 1

    full, _ = run_fake(camera_map())
    assert full["query_status"] == "成功" and full["osd_name"] == "地下负二入口"
    assert full["osd_display"] == "已启用通道名称显示"
    conflict, _ = run_fake(camera_map(stream_name="另一个名称"))
    assert conflict["query_status"] == "待人工确认" and not conflict["osd_name"]
    partial_map = camera_map()
    partial_map[ENDPOINTS["video_input"]] = unsupported()
    partial_map[ENDPOINTS["overlay_video"]] = denied()
    partial, _ = run_fake(partial_map)
    assert partial["query_status"] == "部分成功" and partial["osd_name"] == "地下负二入口"
    assert "notSupport" in partial["diagnostics"]["video_input"]
    assert partial["osd_display"] == "显示开关无读取权限"
    unsupported_map = camera_map()
    for key in ENDPOINTS:
        unsupported_map[ENDPOINTS[key]] = unsupported()
    unsupported_result, _ = run_fake(unsupported_map)
    assert unsupported_result["query_status"] == "接口不支持"
    fallback_map = camera_map()
    fallback_map[DEVICE_INFO] = {"status": 404}
    fallback_map[ENDPOINTS["video_input"]] = unsupported()
    fallback, _ = run_fake(fallback_map)
    assert fallback["query_status"] == "部分成功" and fallback["osd_name"] == "地下负二入口"
    assert "将继续尝试摄像机接口" in fallback["note"]
    bad_xml, calls = run_fake({DEVICE_INFO: {"status": 200, "parse_error": "not xml"}})
    assert bad_xml["query_status"] == "无法识别设备" and len(calls) == 1

    assert normalize_passwords(["one", "", "one", "two"]) == ["one", "two"]
    rotation_map = camera_map()
    rotation_calls = []

    def rotation_fetch(opener, url, timeout):
        path = url[url.index("/ISAPI"):]
        rotation_calls.append(path)
        if path == DEVICE_INFO and rotation_calls.count(DEVICE_INFO) < 3:
            return {"status": 401, "auth_scheme": "Digest"}
        return rotation_map[path]

    rotated = read_one("192.168.30.20", "admin", ["bad-one", "bad-two", "good-three"], fetcher=rotation_fetch)
    assert rotated["query_status"] == "成功" and rotated["password_index"] == 3
    assert rotated["auth_attempts"] == 3 and not rotated["auth_failure"]
    assert rotation_calls.count(DEVICE_INFO) == 3 and len(rotation_calls) == 6
    assert "前 2 个候选密码认证失败" in rotated["note"]

    failed_calls = []

    def failed_fetch(opener, url, timeout):
        path = url[url.index("/ISAPI"):]
        failed_calls.append(path)
        return {"status": 401, "auth_scheme": "Digest"}

    all_failed = read_one("192.168.30.20", "admin", ["p1", "p2", "p3", "p4"], fetcher=failed_fetch)
    assert all_failed["query_status"] == "认证失败" and all_failed["auth_failure"]
    assert all_failed["auth_attempts"] == 4 and all_failed["password_index"] == ""
    assert failed_calls == [DEVICE_INFO] * 4 and "4 个候选密码" in all_failed["note"]

    permission_calls = []

    def permission_fetch(opener, url, timeout):
        permission_calls.append(url)
        return denied()

    no_rotate = read_one("192.168.30.20", "admin", ["one", "two"], fetcher=permission_fetch)
    assert no_rotate["query_status"] == "无权限" and no_rotate["auth_attempts"] == 1
    assert len(permission_calls) == 1

    fallback_calls = []
    fallback_success = camera_map()
    fallback_success[DEVICE_INFO] = {"status": 404}

    def fallback_auth_fetch(opener, url, timeout):
        path = url[url.index("/ISAPI"):]
        fallback_calls.append(path)
        if path == DEVICE_INFO:
            return {"status": 404}
        if fallback_calls.count(DEVICE_INFO) == 1:
            return {"status": 401, "auth_scheme": "Digest"}
        return fallback_success[path]

    fallback_rotated = read_one("192.168.30.20", "admin", ["bad", "good"], fetcher=fallback_auth_fetch)
    assert fallback_rotated["query_status"] == "成功" and fallback_rotated["password_index"] == 2
    assert fallback_calls.count(DEVICE_INFO) == 2

    def unexpected_fetch(opener, url, timeout):
        raise AssertionError("无效候选密码数量不应发起请求")

    rejected = read_one("192.168.30.20", "admin", ["1", "2", "3", "4", "5"], fetcher=unexpected_fetch)
    assert rejected["query_status"] == "凭据不完整" and rejected["auth_attempts"] == 0

    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "results.csv"
        write_csv(path, [switch, partial])
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        assert rows[0]["设备型号"] == "DS-3E1518P-S" and rows[0]["查询状态"] == "非摄像机"
        assert rows[0]["使用候选密码序号"] == "1" and rows[0]["已尝试密码数"] == "1"
        assert "test-placeholder" not in path.read_text(encoding="utf-8-sig")
        assert "notSupport" in rows[1]["视频输入接口状态"]
    assert csv_safe("=1+1") == "'=1+1"
    assert csv_safe("正常名称") == "正常名称"
    print("SELF_TEST_OK：地址解析、设备预检、1～4密码轮询、非密码错误不轮询、接口容错及CSV诊断字段均通过")


class OSDApp:
    def __init__(self, root):
        self.root = root
        self.root.title(f"{APP_NAME}  v{VERSION}")
        self.root.minsize(1080, 720)
        self.root.geometry("1180x780")
        self.events = queue.Queue()
        self.results = []
        self.busy = False
        self.close_after_stop = False
        self.stop_event = threading.Event()
        self._build_style()
        self._build_ui()
        self._load_default_ips()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.poll_events)

    def _build_style(self):
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont"):
            font.nametofont(name).configure(family="Microsoft YaHei UI", size=10)
        style = ttk.Style()
        style.configure("Accent.TButton", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Treeview", rowheight=27)
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 10, "bold"))

    def _build_ui(self):
        main = ttk.Frame(self.root, padding=14)
        main.pack(fill="both", expand=True)
        ttk.Label(main, text="海康摄像机 OSD 名称批量查询", font=("Microsoft YaHei UI", 16, "bold"),
                  foreground="#5c4632").pack(anchor="w", pady=(0, 4))
        ttk.Label(main, text="第 1 步输入 IP 范围  →  第 2 步输入统一账号和 1～4 个密码  →  第 3 步自动识别设备并查询 OSD",
                  foreground="#6b5b47", wraplength=1050).pack(anchor="w", pady=(0, 10))

        credentials = ttk.LabelFrame(main, text="统一用户名 + 1～4 个备选密码（均不保存）", padding=10)
        credentials.pack(fill="x")
        ttk.Label(credentials, text="用户名：").grid(row=0, column=0, sticky="e", padx=5, pady=5)
        self.user_var = tk.StringVar(value="admin")
        ttk.Entry(credentials, textvariable=self.user_var, width=24).grid(row=0, column=1, sticky="w", padx=5)
        self.pass_var = tk.StringVar()
        self.pass_vars = [self.pass_var] + [tk.StringVar() for _ in range(3)]
        self.pass_entries = []
        positions = [(0, 2, "密码1（首选）："), (1, 0, "密码2："), (1, 2, "密码3："), (1, 4, "密码4：")]
        for var, (row, column, label) in zip(self.pass_vars, positions):
            ttk.Label(credentials, text=label).grid(row=row, column=column, sticky="e", padx=5, pady=5)
            entry = ttk.Entry(credentials, textvariable=var, width=24, show="●")
            entry.grid(row=row, column=column + 1, sticky="w", padx=5)
            entry.bind("<Return>", lambda event: self.start())
            self.pass_entries.append(entry)
        self.pass_entry = self.pass_entries[0]
        ttk.Label(credentials, text="单请求超时（秒）：").grid(row=0, column=4, sticky="e", padx=5)
        self.timeout_var = tk.IntVar(value=7)
        ttk.Spinbox(credentials, from_=3, to=20, textvariable=self.timeout_var, width=6).grid(row=0, column=5, sticky="w")
        ttk.Label(credentials, text="按顺序尝试；空白和重复密码自动忽略，认证成功即停止轮询。",
                  foreground="#777777").grid(row=2, column=0, columnspan=6, sticky="w", padx=5, pady=(3, 0))

        list_frame = ttk.LabelFrame(main, text="摄像机 IP／范围（如 172.16.55.4-117 或 172.16.55.0/24，可混合粘贴）", padding=10)
        list_frame.pack(fill="x", pady=(10, 8))
        self.ip_text = scrolledtext.ScrolledText(list_frame, height=7, wrap="none", undo=True)
        self.ip_text.pack(fill="x", expand=True)
        self.ip_text.bind("<KeyRelease>", lambda event: self.update_ip_count())
        list_buttons = ttk.Frame(list_frame)
        list_buttons.pack(fill="x", pady=(7, 0))
        ttk.Button(list_buttons, text="导入并追加 IP 清单", command=self.import_ips).pack(side="left")
        ttk.Button(list_buttons, text="清空编辑区", command=self.clear_ips).pack(side="left", padx=7)
        self.ip_count_var = tk.StringVar(value="有效 IP：0 个（范围自动展开去重）")
        ttk.Label(list_buttons, textvariable=self.ip_count_var, foreground="#8b6f52").pack(side="left", padx=12)
        ttk.Label(list_buttons, text="替换清单时：先清空，再导入", foreground="#777777").pack(side="right")

        controls = ttk.Frame(main)
        controls.pack(fill="x", pady=5)
        self.start_button = ttk.Button(controls, text="开始批量只读查询", command=self.start, style="Accent.TButton")
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="停止", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=7)
        self.export_button = ttk.Button(controls, text="导出结果 CSV（Excel 可打开）", command=self.export, state="disabled")
        self.export_button.pack(side="left", padx=7)
        self.progress = ttk.Progressbar(controls, mode="determinate", length=270)
        self.progress.pack(side="right", fill="x", expand=True, padx=(15, 0))
        self.status_var = tk.StringVar(value="请核对 IP 清单并输入统一账号和 1～4 个备选密码；查询仅发送只读 GET，不修改配置、不抓图")
        ttk.Label(main, textvariable=self.status_var, foreground="#8b6f52", wraplength=1050).pack(anchor="w", pady=(3, 8))

        result_frame = ttk.LabelFrame(main, text="查询结果（双击任意结果行查看详细诊断）", padding=8)
        result_frame.pack(fill="both", expand=True)
        result_frame.rowconfigure(0, weight=1)
        result_frame.columnconfigure(0, weight=1)
        columns = ("ip", "device", "osd_name", "osd_display", "query_status", "name_match")
        self.tree = ttk.Treeview(result_frame, columns=columns, show="headings")
        headings = {"ip": "IP地址", "device": "设备型号／类型", "osd_name": "OSD摄像机名称", "osd_display": "OSD显示状态", "query_status": "查询状态", "name_match": "名称核对"}
        widths = {"ip": 140, "device": 220, "osd_name": 210, "osd_display": 180, "query_status": 130, "name_match": 190}
        for key in columns:
            self.tree.heading(key, text=headings[key])
            self.tree.column(key, width=widths[key], anchor="w")
        scroll_y = ttk.Scrollbar(result_frame, orient="vertical", command=self.tree.yview)
        scroll_x = ttk.Scrollbar(result_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll_y.grid(row=0, column=1, sticky="ns")
        scroll_x.grid(row=1, column=0, sticky="ew")
        self.tree.bind("<Double-1>", self.show_result_detail)
        self.tree.tag_configure("ok", background="#edf6ea")
        self.tree.tag_configure("warn", background="#fff4cc")
        self.tree.tag_configure("error", background="#fde8e6")
        self.tree.tag_configure("neutral", background="#f0f0f0")
        ttk.Label(result_frame, text="提示：非摄像机会自动跳过；接口不支持、无权限和认证失败分别显示，不再混为同一种错误。",
                  foreground="#777777", wraplength=1000).grid(row=2, column=0, columnspan=2, sticky="w", pady=(7, 0))
        ttk.Label(main, text="安全边界：单次最多 1024 个地址；每台最多尝试 4 个密码，全部失败后继续下一 IP；禁用代理和跨主机重定向；可手动停止并导出结果。",
                  foreground="#777777", wraplength=1050).pack(anchor="w", pady=(8, 0))

    def _load_default_ips(self):
        if DEFAULT_IP_FILE.exists():
            text = DEFAULT_IP_FILE.read_text(encoding="utf-8-sig", errors="replace").strip()
            if text:
                self.ip_text.insert("1.0", text)
                self.update_ip_count()
                ips, errors = parse_ip_input(text)
                message = f"已载入同目录 IP清单.txt，展开后共 {len(ips)} 个地址；请核对后查询"
                if errors:
                    message += f"；有 {len(errors)} 项范围错误需修正"
                self.status_var.set(message)

    def update_ip_count(self):
        ips, errors = parse_ip_input(self.ip_text.get("1.0", "end"))
        message = f"有效 IP：{len(ips)} 个（范围已展开去重）"
        if errors:
            message += f"；{len(errors)} 项范围错误"
        self.ip_count_var.set(message)

    def import_ips(self):
        path = filedialog.askopenfilename(title="选择 IP 清单", filetypes=[("文本或CSV", "*.txt *.csv *.log"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            raw = Path(path).read_bytes()
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("gb18030", errors="replace")
            imported, errors = parse_ip_input(text)
            current, current_errors = parse_ip_input(self.ip_text.get("1.0", "end"))
            all_errors = current_errors + errors
            if all_errors:
                messagebox.showwarning("IP 范围需修正", "\n".join(all_errors[:5]))
                return
            if not imported:
                messagebox.showwarning("未找到 IP", "所选文件中没有有效的 IPv4 地址、范围或网段。")
                return
            combined = current + imported
            self.ip_text.delete("1.0", "end")
            self.ip_text.insert("1.0", "\n".join(extract_ips("\n".join(combined))))
            self.update_ip_count()
            self.status_var.set(f"已追加 {len(imported)} 个地址，范围已展开并自动去重")
        except Exception as exc:
            messagebox.showerror("导入失败", f"{type(exc).__name__}: {exc}")

    def clear_ips(self):
        if self.ip_text.get("1.0", "end").strip() and not messagebox.askyesno("确认清空", "仅清空编辑区，不删除任何文件。是否继续？"):
            return
        self.ip_text.delete("1.0", "end")
        self.update_ip_count()

    def get_passwords(self):
        return normalize_passwords([var.get() for var in self.pass_vars])

    def start(self):
        if self.busy:
            return
        ips, errors = parse_ip_input(self.ip_text.get("1.0", "end"))
        username = self.user_var.get().strip()
        passwords = self.get_passwords()
        if errors:
            details = "\n".join(errors[:5])
            if len(errors) > 5:
                details += f"\n另有 {len(errors) - 5} 项错误"
            messagebox.showwarning("IP 范围有误", details + "\n\n请修正后再查询，工具不会只查询其中一部分。")
            return
        if not ips:
            messagebox.showwarning("IP 清单为空", "请输入或导入至少一个有效摄像机 IP、范围或网段。")
            return
        if not username or not passwords:
            messagebox.showwarning("凭据不完整", "请输入统一用户名，并至少填写一个备选密码。")
            return
        try:
            timeout = max(3, min(20, int(self.timeout_var.get())))
        except Exception:
            timeout = 7
            self.timeout_var.set(timeout)
        if not messagebox.askokcancel("确认只读查询", f"将向清单中的 {len(ips)} 个 IP 使用同一用户名和 {len(passwords)} 个备选密码进行认证查询。\n\n每台设备按顺序尝试，认证成功即停止；全部密码失败后继续下一台，连续失败不会自动停止。仅发送 GET，不修改配置、不抓图。\n\n每台设备最多尝试 4 个密码，可能产生认证日志或触发账号锁定。请确认这些地址均为你有权管理的设备。"):
            return
        self.results = []
        existing_rows = self.tree.get_children()
        if existing_rows:
            self.tree.delete(*existing_rows)
        self.progress.configure(maximum=len(ips), value=0)
        self.stop_event.clear()
        self.busy = True
        self.start_button.config(state="disabled")
        self.stop_button.config(state="normal")
        self.export_button.config(state="disabled")
        for entry in self.pass_entries:
            entry.config(state="disabled")
        for var in self.pass_vars:
            var.set("")
        self.status_var.set(f"准备查询 {len(ips)} 台设备；密码输入框已清空")
        threading.Thread(target=self.run_batch, args=(ips, username, passwords, timeout), daemon=False).start()

    def run_batch(self, ips, username, passwords, timeout):
        results = []
        stop_reason = ""
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                for start in range(0, len(ips), 6):
                    if self.stop_event.is_set():
                        stop_reason = "用户停止"
                        break
                    chunk = ips[start:start + 6]
                    futures = [pool.submit(read_one, ip, username, passwords, timeout) for ip in chunk]
                    for future in futures:
                        item = future.result()
                        results.append(item)
                        self.events.put(("progress", item, len(results), len(ips)))
            self.events.put(("done", results, stop_reason, ""))
        except Exception as exc:
            self.events.put(("done", results, stop_reason, f"{type(exc).__name__}: {exc}"))
        finally:
            passwords = []

    def poll_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "progress":
                    _, item, done, total = event
                    self.add_result_row(item)
                    self.progress.configure(value=done)
                    self.status_var.set(f"已处理 {done}/{total}：{item['ip']}  {item['query_status']}")
                elif event[0] == "done":
                    _, results, stop_reason, fatal = event
                    self.finish(results, stop_reason, fatal)
        except queue.Empty:
            pass
        try:
            if self.root.winfo_exists():
                self.root.after(100, self.poll_events)
        except tk.TclError:
            pass

    def add_result_row(self, item):
        if item["query_status"] == "成功":
            tag = "ok"
        elif item["query_status"] == "非摄像机":
            tag = "neutral"
        elif item["query_status"] in ("部分成功", "待人工确认", "未读取到名称", "接口不支持"):
            tag = "warn"
        else:
            tag = "error"
        device = " / ".join(filter(None, (item.get("model", ""), item.get("device_type", "")))) or "未识别"
        self.results.append(item)
        self.tree.insert("", "end", values=(item["ip"], device, item["osd_name"], item["osd_display"], item["query_status"], item["name_match"]), tags=(tag,))
        self.tree.yview_moveto(1)

    def show_result_detail(self, event=None):
        selection = self.tree.selection()
        if not selection:
            return
        index = self.tree.index(selection[0])
        if index >= len(self.results):
            return
        item = self.results[index]
        lines = [
            f"IP地址：{item['ip']}",
            f"设备型号：{item.get('model', '') or '未识别'}",
            f"设备类型：{item.get('device_type', '') or '未识别'}",
            f"设备名称：{item.get('device_name', '') or '未读取到'}",
            f"固件版本：{item.get('firmware', '') or '未读取到'}",
            f"查询状态：{item['query_status']}",
            f"使用候选密码序号：{item.get('password_index', '') or '未通过认证'}",
            f"已尝试密码数：{item.get('auth_attempts', 0)}",
            f"OSD名称：{item['osd_name'] or '未读取到'}",
            f"视频输入名称：{item['video_input_name'] or '未读取到'}",
            f"流媒体名称：{item['stream_name'] or '未读取到'}",
            "",
            "接口诊断：",
        ]
        for key in ("device_info", "video_input", "stream", "overlay_video"):
            if key in item.get("statuses", {}):
                detail = item.get("diagnostics", {}).get(key, item["statuses"][key])
                lines.append(f"{ENDPOINT_LABELS[key]}：{detail}")
        if item.get("note"):
            lines.extend(["", "备注：", item["note"]])
        messagebox.showinfo("单台查询详情", "\n".join(lines), parent=self.root)

    def finish(self, results, stop_reason, fatal):
        self.results = results
        self.busy = False
        for var in self.pass_vars:
            var.set("")
        for entry in self.pass_entries:
            entry.config(state="normal")
        self.start_button.config(state="normal")
        self.stop_button.config(state="disabled")
        self.export_button.config(state="normal" if results else "disabled")
        counts = Counter(item["query_status"] for item in results)
        names = sum(bool(item["osd_name"]) for item in results)
        message = f"结束：已处理 {len(results)} 台，取得 {names} 个 OSD 名称；成功 {counts.get('成功', 0)}，部分成功 {counts.get('部分成功', 0)}，非摄像机 {counts.get('非摄像机', 0)}，认证失败 {counts.get('认证失败', 0)}。"
        if stop_reason:
            message += stop_reason
        if fatal:
            message += "；程序异常：" + fatal
        if results:
            message += "请点击“导出结果 CSV”保存；双击结果行可查看详细诊断。"
        self.status_var.set(message)
        if self.close_after_stop:
            self.root.destroy()

    def stop(self):
        if self.busy:
            self.stop_event.set()
            self.stop_button.config(state="disabled")
            self.status_var.set("已请求停止；当前小批次完成后可导出已查询结果……")

    def on_close(self):
        if self.busy:
            if messagebox.askyesno("停止并退出", "正在执行的少量请求会先完成，然后退出。是否停止？"):
                self.close_after_stop = True
                self.stop_event.set()
        else:
            self.root.destroy()

    def export(self):
        if not self.results:
            messagebox.showwarning("没有结果", "请先执行查询。")
            return
        path = filedialog.asksaveasfilename(
            title="导出 OSD 查询结果",
            defaultextension=".csv",
            initialfile="海康OSD名称_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".csv",
            filetypes=[("CSV（Excel 可打开）", "*.csv")],
        )
        if not path:
            return
        try:
            write_csv(path, self.results)
            self.status_var.set(f"结果已导出：{path}")
            messagebox.showinfo("导出完成", f"已保存 {len(self.results)} 条结果：\n{path}")
        except Exception as exc:
            messagebox.showerror("导出失败", f"{type(exc).__name__}: {exc}")


def main():
    import sys
    if "--self-test" in sys.argv:
        self_test()
        return
    root = tk.Tk()
    app = OSDApp(root)
    if "--ui-smoke-test" in sys.argv:
        root.after(800, root.destroy)
    root.mainloop()
    if "--ui-smoke-test" in sys.argv:
        print("UI_SMOKE_TEST_OK")


if __name__ == "__main__":
    main()
