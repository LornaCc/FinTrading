"""安全工具：文件名净化、上传校验、SSRF 防护（仅允许公网 HTTP/HTTPS）。"""
import ipaddress
import re
import socket
import unicodedata

ALLOWED_URL_CONTENT_TYPES = {
    "text/html", "text/plain", "application/xhtml+xml",
    "application/json", "text/markdown",
    "application/pdf", "application/x-pdf",
}

# 明确拒绝的网段（含云元数据 169.254.169.254 所在链路本地段、CGNAT 等）
_DENIED_V4 = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
)]
_DENIED_V6 = [ipaddress.ip_network(n) for n in (
    "::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8", "2001:db8::/32",
)]


class SecurityError(Exception):
    pass


def safe_display_filename(name: str, fallback: str = "file") -> str:
    """去除路径成分与控制字符，仅作为展示名；磁盘存储一律用服务端生成的 ID。"""
    name = name.replace("\\", "/").split("/")[-1] or fallback
    name = unicodedata.normalize("NFC", name)
    name = "".join(ch for ch in name if not unicodedata.category(ch).startswith("C"))
    name = re.sub(r'[^\w.\-\u4e00-\u9fff ()（）【】\[\]]+', "_", name).strip("._ ")
    return name[:120] or fallback


def validate_upload_filename(filename: str, allowed_exts: set[str]) -> str:
    clean = safe_display_filename(filename)
    ext = "." + clean.rsplit(".", 1)[-1].lower() if "." in clean else ""
    if ext not in allowed_exts:
        raise SecurityError(
            f"不支持的文件类型 “{ext or clean}”，当前支持：{', '.join(sorted(allowed_exts))}"
        )
    if len(clean.encode("utf-8")) > 255:
        raise SecurityError("文件名过长")
    return clean


def _check_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, host: str) -> None:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    denied = _DENIED_V4 if addr.version == 4 else _DENIED_V6
    if any(addr in net for net in denied):
        raise SecurityError(f"拒绝访问非公网地址：{host}")
    if (addr.is_private or addr.is_loopback or addr.is_link_local
            or addr.is_multicast or addr.is_reserved or addr.is_unspecified
            or not addr.is_global):
        raise SecurityError(f"拒绝访问非公网地址：{host}")


def ensure_public_host(host: str) -> None:
    """校验主机名（含其全部解析结果）是公网地址，拒绝本机/私网/链路本地/元数据地址。"""
    if not host:
        raise SecurityError("缺少主机名")
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is not None:
        _check_ip(ip, host)
        return
    try:
        infos = socket.getaddrinfo(host.strip("[]"), None)
    except socket.gaierror as e:
        raise SecurityError(f"主机名无法解析：{host}") from e
    seen: set[str] = set()
    for info in infos:
        addr_str = info[4][0]
        if addr_str in seen:
            continue
        seen.add(addr_str)
        try:
            ip = ipaddress.ip_address(addr_str.split("%")[0])
        except ValueError:
            raise SecurityError(f"无法识别的地址：{addr_str}")
        _check_ip(ip, host)
    if not seen:
        raise SecurityError(f"主机名没有解析结果：{host}")
