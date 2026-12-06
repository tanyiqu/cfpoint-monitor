# -*- coding: utf-8 -*-
"""
QQ 扫码登录（QQ 互联 PC 授权）。

用途
----
「账号管理 → 添加账号 → QQ 扫码登录」用它代替手工复制 Cookie：

    1. 后端按活动页真实的登录链路请求 graph.qq.com 的授权页，再取 xlogin
       里的登录态 Cookie（pt_login_sig），最后向 ptqrshow 要一张二维码；
    2. 前端把二维码显示出来，用手机 QQ 扫码并在手机上确认；
    3. 后端轮询 ptqrlogin：66=待扫码 / 67=已扫码待确认 / 65=已失效 /
       0=登录成功（其余是取消、失败等）；
    4. 成功后先走一遍 check_sig 把 uin / skey / p_skey 落进 Cookie，再请求
       活动页同款的 QQ 互联授权地址，拿到一次性的授权 code（首次登录会停在
       「授权」页，这里自动提交一次，等价于在弹窗里点「授权」）；
    5. 用 code 调 ams.game.qq.com 的 userLoginSvr 换成 openid / access_token，
       拼成与手工复制**完全同构**的 Cookie 字符串。

拼出来的 Cookie 交给现有的 POST /api/accounts 即可，新增账号的校验、
角色信息、快照、大区全部复用原有逻辑，这里不碰数据库。

为什么这样做
------------
* 活动页的 ide 接口要的是 openid / access_token / appid / acctype 四个值，
  它们本来就是 QQ 互联登录成功后写进 qq.com 域的 Cookie，扫码链路拿到的
  正是同一份凭证，所以行为与「F12 复制 Cookie」完全一致；
* 全程只用标准库（urllib + http.cookiejar），与项目「只依赖 Flask」
  的约定保持一致；
* 不保存 QQ 密码、不保存授权 code（用完即弃），也不做任何自动重登。

协议要点（改动前请先读）
------------------------
* 登录 iframe 的固定参数：appid=716027609、daid=383、style=33，
  真正的业务 appid 走 pt_3rd_aid（CF 活动页是 102800680）；
* ptqrtoken 由 qrsig 经 hash33 算出，算法错了会一直返回「二维码未失效」；
* 授权 code 只能换一次，换完就置为成功态，后续轮询直接返回缓存结果；
* 二维码约 2 分钟过期，过期后调用 refresh() 在同一会话里换一张，
  这样不用重新走一遍 xlogin。
"""

import base64
import http.cookiejar
import json
import re
import threading
import time
import urllib.parse
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

import cf_cfpoint as cf

# ---------------------------------------------------------------- 常量
# 登录框（ptlogin）固定参数：所有 QQ 互联站点共用这一组
PTLOGIN_APPID = "716027609"
PTLOGIN_DAID = "383"
PTLOGIN_STYLE = "33"

XSLOGIN_URL = "https://xui.ptlogin2.qq.com/cgi-bin/xlogin"
PTQR_SHOW_URL = "https://ptlogin2.qq.com/ptqrshow"
PTQR_LOGIN_URL = "https://ptlogin2.qq.com/ptqrlogin"

GRAPH_AUTHORIZE_URL = "https://graph.qq.com/oauth2.0/authorize"
GRAPH_LOGIN_JUMP = "https://graph.qq.com/oauth2.0/login_jump"

# QQ 互联换 openid / access_token 的接口（活动页 Milo SDK 用的是同一个）
AMS_LOGIN_URL = "https://ams.game.qq.com/ams/userLoginSvr"
# 活动页（cf.qq.com）自己声明的授权回调页，换凭证时要原样带上
QC_REDIRECT_BASE = "https://milo.qq.com/comm-htdocs/login/qc_redirect.html"

# 扫码会话在内存里保留多久（秒）。二维码本身约 2 分钟过期，
# 这里留足余量，方便用户看到「已失效」后再点刷新。
SESSION_TTL = 300
# 最多同时保留多少个会话，超出时丢掉最早的
MAX_SESSIONS = 8

BASE_HEADERS = {
    "User-Agent": cf.USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}


class QrLoginError(Exception):
    """扫码链路的可读错误。kind: network / qr / authorize / exchange / error"""

    def __init__(self, message, kind="error"):
        super().__init__(message)
        self.kind = kind


def _hash33(text):
    """
    QQ 登录用的 hash33：ptqrtoken 与 g_tk 都是这套算法。

        h = 0
        for c in text: h += (h << 5) + ord(c)
        return h & 0x7fffffff
    """
    value = 0
    for ch in text or "":
        value += (value << 5) + ord(ch)
    return value & 0x7FFFFFFF


def shorten_url(url, limit=90):
    """把长 URL 压成「协议 + 域名 + 路径 + 少量 query」，用于日志与轨迹。"""
    parts = urllib.parse.urlsplit(url or "")
    text = "%s://%s%s" % (parts.scheme, parts.hostname or "", parts.path)
    if parts.query:
        text += "?" + parts.query[:40]
    return text[:limit]


def collect_api_ids(page_text):
    """
    从授权页里收集「已勾选 / 已禁用」的授权项 id（input[name=api_choose]）。

    浏览器提交授权时，openapi 就是这些 value 用 `_` 拼起来的
    （qlogin_v2.js 的 getStats：`if (ac.checked || ac.disabled)`），
    一个都没有才退成 `#`。这一步必须照抄 —— 少了默认的 1010，
    服务端会认为授权项和页面对不上而拒绝授权。
    """
    ids = []
    for tag in re.findall(r"<input[^>]*name=[\"']?api_choose[\"']?[^>]*>", page_text, re.I):
        value = re.search(r"value=[\"']([^\"']+)[\"']", tag, re.I)
        if not value:
            continue
        if re.search(r"\bchecked\b", tag, re.I) or re.search(r"\bdisabled\b", tag, re.I):
            ids.append(value.group(1))
    return ids or ["#"]


def decode_authorize_body(text):
    """
    解析授权接口的响应正文，返回 (code, callback, ret, msg)。

    正常返回是 `{"ret":0,"callback":"https://...&code=xxxx"}`，有时被包成
    `try{...}catch(e){}`。这里用 raw_decode 只取开头那个 JSON 对象，
    后面的尾巴不影响，解析不出来时全部返回空值 / None，交给调用方兜底。
    """
    start = text.find("{")
    if start < 0:
        return "", "", None, ""
    try:
        obj, _end = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return "", "", None, ""
    if not isinstance(obj, dict):
        return "", "", None, ""
    callback = str(obj.get("callback") or "")
    code = QrSession._extract_code(callback)
    return code, callback, obj.get("ret"), str(obj.get("msg") or obj.get("errmsg") or "")


class _RedirectRecorder(HTTPRedirectHandler):
    """记录跳转链，用来在最后一份 URL 里找 `code=`。"""

    def __init__(self, hops):
        super().__init__()
        self.hops = hops

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            self.hops.append(newurl)
        except Exception:                     # 记录失败不影响正常跳转
            pass
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class QrSession:
    """
    一次扫码登录会话 = 一个独立的 Cookie 容器 + 一张二维码 + 一份状态。

    会话内所有请求共用同一个 opener，Cookie 才能在 xlogin / ptlogin /
    graph / ams 之间串起来（登录态就靠它）。
    """

    def __init__(self, appid=None):
        self.sid = uuid.uuid4().hex
        self.appid = str(appid or cf.DEFAULT_APPID)
        self.created_at = time.time()
        self.updated_at = self.created_at

        # 同一个会话的轮询串行化：ptqrlogin 是有状态的，并发轮询会互相干扰
        self.lock = threading.Lock()
        self.jar = http.cookiejar.CookieJar()
        self.hops = []
        self.opener = build_opener(_RedirectRecorder(self.hops),
                                  HTTPCookieProcessor(self.jar))

        # 状态机：new → waiting → scanned → authorizing → success
        #         任一阶段的失败落到 failed / expired
        self.status = "new"
        self.message = ""
        self.qr_png = b""
        self.qr_expires_at = 0.0
        self.qrsig = ""
        self.ptqrtoken = ""
        self.qq_nick = ""
        # xlogin 页面地址，check_sig / 授权请求的 Referer 用它
        self.xlogin_url = ""
        # 授权表单里的 ui：浏览器会从 cookie 读、没有就生成并写回，会话内复用
        self.ui = str(uuid.uuid4()).upper()
        self._set_cookie("ui", self.ui)
        # 命令行自检时置 True，把每一步请求 / 响应打到终端
        self.debug = False

        self.openid = ""
        self.access_token = ""
        self.refresh_token = ""
        self.expires_in = 0
        self.cookie = ""
        # 自动授权失败时的服务端原因，拼进错误提示方便排查
        self._authorize_error = ""
        # 排查轨迹（check_sig / 授权页类型 / 换凭证结果），失败时一并展示
        self.trace = []

        # 授权回调：带上 parent_domain 让 milo 的回调页认得来源站点
        self.redirect_uri = (
            QC_REDIRECT_BASE + "?parent_domain="
            + urllib.parse.quote("https://cf.qq.com", safe="")
            + "&isMiloSDK=1&isPc=1"
        )

    # ------------------------------------------------------------ 对外状态
    def snapshot(self):
        """给接口层用的会话快照（只含展示需要的字段）。"""
        remain = 0
        if self.qr_expires_at:
            remain = max(0, int(self.qr_expires_at - time.time()))
        image = ""
        if self.qr_png:
            image = "data:image/png;base64," + base64.b64encode(self.qr_png).decode("ascii")
        return {
            "sid": self.sid,
            "status": self.status,
            "message": self.message,
            "nickname": self.qq_nick,
            "appid": self.appid,
            "expires_in": remain,
            "image": image,
            # 只有成功时才有 Cookie，避免前端误用半成品
            "cookie": self.cookie if self.status == "success" else "",
            "openid_tail": self.openid[-6:] if self.openid else "",
            # 排查轨迹：成功时也有，失败时界面会直接显示出来
            "trace": list(self.trace),
        }

    # ------------------------------------------------------------ 内部工具
    def _cookie(self, name):
        for item in self.jar:
            if item.name == name and item.value:
                return item.value
        return ""

    def _set_cookie(self, name, value, domain=".qq.com"):
        """往会话 Cookie 里塞一个值（http.cookiejar 的标准写法）。"""
        item = http.cookiejar.Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain=domain, domain_specified=True, domain_initial_dot=True,
            path="/", path_specified=True, secure=False, expires=None,
            discard=True, comment=None, comment_url=None, rest={}, rfc2109=False)
        self.jar.set_cookie(item)

    def _cookie_header_for(self, url):
        """
        拼一条给本次请求用的 Cookie 头。

        为什么不直接交给 cookiejar：登录成功后，skey / p_skey 有被写在
        `ptlogin2.graph.qq.com` 这类窄域名上的情况，而真正要用它们的
        `graph.qq.com/oauth2.0/authorize` 属于另一个域名，按作用域匹配就会漏掉。
        这里在「域名匹配」的基础上，把登录关键项（uin / skey / p_skey / p_uin）
        无条件兜底带上，p_skey 在哪儿都不会丢。
        """
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        picked = {}
        for item in self.jar:
            if not item.value:
                continue
            domain = (item.domain or "").lstrip(".").lower()
            if domain and (host == domain or host.endswith("." + domain)):
                picked[item.name] = item.value
        for name in ("uin", "skey", "p_skey", "p_uin"):
            value = self._cookie(name)
            if value:
                picked.setdefault(name, value)
        return "; ".join("%s=%s" % (k, v) for k, v in picked.items())

    def _trace(self, text):
        """记一条排查轨迹：失败时随会话返回，界面直接显示，省得反复抓包。"""
        self.trace.append(text)
        if len(self.trace) > 8:
            del self.trace[:-8]

    def _auth_headers(self, url, referer=""):
        """授权相关请求的公共头：Cookie（带登录项兜底）+ Referer。"""
        headers = {}
        cookie = self._cookie_header_for(url)
        if cookie:
            headers["Cookie"] = cookie
        if referer:
            headers["Referer"] = referer
        return headers

    def _request(self, url, data=None, timeout=15, headers=None):
        """发一次请求，返回 (最终地址, 响应字节)；网络错误统一成 QrLoginError。"""
        merged = dict(BASE_HEADERS)
        if headers:
            merged.update(headers)
        method = "POST" if data is not None else "GET"
        req = Request(url, data=data, headers=merged, method=method)
        if self.debug:
            print("  → %s %s" % (method, shorten_url(url)))
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                body = resp.read()
                if self.debug:
                    print("  ← %s %s（%d 字节）" % (resp.status, shorten_url(resp.geturl()),
                                                 len(body)))
                    # 只打印 Cookie 名与所在域：排查「p_skey 有没有下来、落在哪个域」
                    for raw in (resp.headers.get_all("Set-Cookie") or [])[:8]:
                        name = raw.split(";")[0].split("=")[0]
                        domain = re.search(r"[Dd]omain=([^;]+)", raw)
                        print("     cookie %s @ %s" % (name, domain.group(1) if domain else "-"))
                return resp.geturl(), body
        except HTTPError as exc:
            raise QrLoginError("请求 %s 返回 HTTP %s" % (urllib.parse.urlsplit(url).hostname,
                                                        exc.code), "network")
        except URLError as exc:
            raise QrLoginError("网络请求失败：%s" % getattr(exc, "reason", exc), "network")
        except OSError as exc:                       # 含 socket.timeout
            raise QrLoginError("网络请求失败：%s" % exc, "network")

    @staticmethod
    def _extract_code(url):
        """从 URL 的 query 里取 QQ 互联授权码 code；没有就返回空串。"""
        if not url:
            return ""
        query = urllib.parse.urlsplit(url).query
        # 注意：parse_qs 不含 code 时返回空列表，这里给个默认值再取，
        # 否则「授权页还没跳回」这种常见情况会直接 IndexError
        values = urllib.parse.parse_qs(query).get("code") or [""]
        return (values[0] or "").strip()

    @staticmethod
    def _parse_result(text):
        """
        解析 ptqrlogin 的返回值，返回 (code, url, msg, nick)。

        返回体形如：
            ptuiCB('66','0','','0','二维码未失效。', '')
            ptuiCB('0','0','https://ssl.ptlogin2.graph.qq.com/check_sig?...','0','登录成功！', '昵称')

        注意：真实返回里「登录成功」那一条的尾巴并不稳定 —— 昵称有时没有、
        逗号后面可能带空格、甚至没有结尾括号，所以只按前 5 段解析，
        昵称能捞到就捞，捞不到不影响流程（它只用于界面展示）。
        """
        match = re.search(
            r"ptuiCB\(\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*,"
            r"\s*'([^']*)'\s*,\s*'([^']*)'", text, re.S)
        if not match:
            raise QrLoginError("扫码状态解析失败：%s" % text.strip()[:300], "qr")

        code, _ret, url, _flag, msg = match.groups()
        nick = ""
        extra = re.match(r"\s*,\s*'([^']*)'", text[match.end():])
        if extra:
            nick = extra.group(1)
        return code, url, msg, nick

    # ------------------------------------------------------------ 第一步：登录态 + 二维码
    def _fetch_login_sig(self):
        """
        取登录框页面，拿到 pt_login_sig（轮询 ptqrlogin 时要带）。

        s_url 固定指向 graph 的 login_jump，pt_3rd_aid 填业务 appid，
        与活动页弹窗里那个 iframe 的地址完全一致。
        """
        params = {
            "appid": PTLOGIN_APPID,
            "daid": PTLOGIN_DAID,
            "style": PTLOGIN_STYLE,
            "hide_title_bar": "1",
            "hide_border": "1",
            "target": "self",
            "s_url": GRAPH_LOGIN_JUMP,
            "pt_3rd_aid": self.appid,
            "pt_feedback_link": "https://support.qq.com/products/77942?customInfo=cf.qq.com.appid%s"
                                % self.appid,
            "theme": "2",
            "verify_theme": "",
        }
        # 登录成功后请求 check_sig / 授权页时带上这个 Referer，尽量贴近浏览器行为
        self.xlogin_url = XSLOGIN_URL + "?" + urllib.parse.urlencode(params)
        self._request(self.xlogin_url, timeout=20)

    def _fetch_qr(self):
        """取一张二维码（PNG）并算出 ptqrtoken。"""
        params = {
            "appid": PTLOGIN_APPID,
            "e": "2",
            "l": "M",
            # s 是尺寸档位：3≈111px、4≈148px、5≈185px。
            # 这里取 4，界面按 132px 缩小显示，扫描更清晰
            "s": "4",
            "d": "72",
            "v": "4",
            "t": "%.17f" % time.time(),
            "daid": PTLOGIN_DAID,
            "pt_3rd_aid": self.appid,
        }
        _, png = self._request(PTQR_SHOW_URL + "?" + urllib.parse.urlencode(params), timeout=20)
        if not png.startswith(b"\x89PNG"):
            raise QrLoginError("取二维码失败：返回不是图片", "qr")
        self.qr_png = png
        self.qrsig = self._cookie("qrsig")
        if not self.qrsig:
            raise QrLoginError("取二维码失败：没有拿到 qrsig", "qr")
        self.ptqrtoken = str(_hash33(self.qrsig))
        # 二维码约 2 分钟过期，留 10 秒余量给前端做倒计时提示
        self.qr_expires_at = time.time() + 170

    # ------------------------------------------------------------ 对外动作
    def start(self):
        """建立会话并取第一张二维码。"""
        with self.lock:
            self.hops.clear()
            self._authorize_error = ""
            self.trace = []
            self._fetch_login_sig()
            self._fetch_qr()
            self.status = "waiting"
            self.message = "等待扫码"
            self.updated_at = time.time()

    def refresh(self):
        """同一会话里换一张二维码（过期后用，省掉重新取登录态的请求）。"""
        with self.lock:
            if self.status == "success":
                return self.snapshot()
            self.hops.clear()
            self.qr_png = b""
            self.qrsig = ""
            self.ptqrtoken = ""
            self._authorize_error = ""
            self.trace = []
            self._fetch_qr()
            self.status = "waiting"
            self.message = "二维码已刷新，请用手机 QQ 扫码"
            self.updated_at = time.time()
            return self.snapshot()

    def poll(self):
        """
        轮询一次扫码状态。

        上一次请求还没回来时直接返回当前快照（前端 1.5~2 秒轮一次，
        不必排队）；已经是终态时也直接返回，不再打接口。
        """
        if not self.lock.acquire(blocking=False):
            return self.snapshot()
        try:
            if self.status in ("success", "failed", "expired"):
                return self.snapshot()
            try:
                self._poll_once()
            except QrLoginError as exc:
                self.status = "failed"
                self.message = str(exc)
            self.updated_at = time.time()
            return self.snapshot()
        finally:
            self.lock.release()

    # ------------------------------------------------------------ 第二步：轮询 ptqrlogin
    def _poll_once(self):
        if not self.ptqrtoken or not self.qrsig:
            raise QrLoginError("扫码会话已失效，请刷新二维码", "qr")

        params = {
            "u1": GRAPH_LOGIN_JUMP,
            "ptqrtoken": self.ptqrtoken,
            "ptredirect": "0",
            "h": "1",
            "t": "1",
            "g": "1",
            "from_ui": "1",
            "ptlang": "2052",
            "action": "0-0-%d" % int(time.time() * 1000),
            "js_ver": "10233",
            "js_type": "1",
            "login_sig": self._cookie("pt_login_sig"),
            "pt_uistyle": "40",
            "aid": PTLOGIN_APPID,
            "daid": PTLOGIN_DAID,
            "pt_3rd_aid": self.appid,
        }
        _, body = self._request(PTQR_LOGIN_URL + "?" + urllib.parse.urlencode(params), timeout=20)
        text = body.decode("utf-8", "replace")
        code, url, msg, nick = self._parse_result(text)

        if code == "0":
            # 登录成功：url 是 check_sig 中转页，顺着它去拿授权 code
            self.qq_nick = nick.strip()
            self.status = "authorizing"
            self.message = "QQ 登录成功，正在获取账号凭证…"
            if not url:
                raise QrLoginError("扫码成功但没有拿到跳转地址", "qr")
            uin = re.search(r"[?&]uin=(\d+)", url)
            self._trace("手机端确认登录成功%s" % ("（QQ %s）" % uin.group(1) if uin else ""))
            self._finish(url)
        elif code == "66":
            self.status = "waiting"
            self.message = "等待扫码"
        elif code == "67":
            self.status = "scanned"
            self.message = "已扫码，请在手机上确认登录"
        elif code == "65":
            self.status = "expired"
            self.message = "二维码已失效，请刷新后重新扫码"
        else:
            # 1=取消登录 2=二维码失效 3=拒绝登录 … 具体文案以服务端为准
            self.status = "failed"
            self.message = msg.strip() or ("扫码登录失败（%s）" % code)

    # ------------------------------------------------------------ 第三步：走完授权拿 code
    def _authorize_url(self):
        """活动页 iframe 用的那个 QQ 互联授权地址（已登录时可能直接回带 code）。"""
        params = {
            "response_type": "code",
            "state": "STATE",
            "client_id": self.appid,
            "redirect_uri": self.redirect_uri,
        }
        return GRAPH_AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)

    def _finish(self, login_url):
        """
        拿授权 code：check_sig（写登录态 Cookie）→ 主动请求授权页 → code。

        为什么不跟着 check_sig 自动跳：它的 s_url 是 graph 的 login_jump，
        login_jump 依赖浏览器里的来源页才能拼出 client_id / redirect_uri。
        这里干脆用自己构造的授权地址再请求一次，参数完全由我们掌握；
        已授权过的账号会直接 302 到回调页（URL 带 code），首次登录会停在
        「授权」页，再自动提交一次授权表单，让扫码之后不需要点鼠标。
        """
        # 少数情况下 ptuiCB 直接给了带 code 的回调地址
        code = self._extract_code(login_url)

        if not code:
            # 1) 走完 check_sig：目的只是让 uin / skey / p_skey 落进 Cookie
            try:
                self._request(login_url, timeout=20, headers=self._auth_headers(
                    login_url, self.xlogin_url or GRAPH_LOGIN_JUMP))
            except QrLoginError as exc:
                raise QrLoginError("完成 QQ 登录时出错：%s" % exc, "authorize")
            logged = "p_skey=%s skey=%s" % (
                "有" if self._cookie("p_skey") else "无",
                "有" if self._cookie("skey") else "无")
            self._trace("check_sig 完成：%s" % logged)

            # 2) 主动请求授权页
            self.hops.clear()
            authorize_url = self._authorize_url()
            try:
                final_url, body = self._request(
                    authorize_url, timeout=20,
                    headers=self._auth_headers(authorize_url, GRAPH_LOGIN_JUMP))
            except QrLoginError as exc:
                raise QrLoginError("请求 QQ 互联授权时出错：%s" % exc, "authorize")

            code = self._extract_code(final_url)
            if not code:
                for hop in reversed(self.hops):
                    code = self._extract_code(hop)
                    if code:
                        break
            if code:
                self._trace("已授权过，授权页直接返回 code")
            else:
                page = body.decode("utf-8", "replace")
                # 授权页其实「登录页 + 授权项模板」是同一份 HTML，光看有没有
                # api_choose 分不出来，靠 isNeedLogin 这个开关判断更准
                need_login = re.search(r"isNeedLogin\s*=\s*true", page, re.I)
                self._trace("授权页：%s，登录态=%s" % (
                    "含授权项" if "api_choose" in page else "无授权项",
                    "需要登录" if need_login else "已登录"))
                # 3) 首次授权：停留在「授权」页，自动点一次
                code = self._auto_authorize(body, final_url)

        if not code:
            hint = ("（QQ 互联返回：%s）" % self._authorize_error) if self._authorize_error else ""
            raise QrLoginError(
                "QQ 已登录，但没有拿到互联授权码%s。请先在浏览器打开活动页完成一次授权，"
                "再回来扫码（也可以改用「粘贴 Cookie」）" % hint, "authorize")

        self._exchange_code(code)

    def _auto_authorize(self, page_body, page_url):
        """
        自动点一次「授权」（首次用某个 QQ 扫码时会走到这里）。

        参数照抄 qlogin_v2.js 里 FormSender 提交的那份：授权项 openapi 必须是
        页面上「已勾选 / 已禁用」那几项的 value 拼起来的（默认就是 1010），
        再带 g_tk（p_skey 的 hash33）防 CSRF。update_auth 在浏览器里取决于
        本次流程是否需要登录，两种取值都试一次，谁先回 code 用谁。
        """
        p_skey = self._cookie("p_skey") or self._cookie("skey")
        if not p_skey:
            self._trace("没有 p_skey / skey，跳过自动授权")
            return ""

        page_text = page_body.decode("utf-8", "replace")
        api_ids = collect_api_ids(page_text)

        query = urllib.parse.parse_qs(urllib.parse.urlsplit(page_url).query)

        def pick(key, default=""):
            return (query.get(key) or [default])[0]

        base = {
            "response_type": pick("response_type", "code"),
            "client_id": pick("client_id", self.appid),
            "redirect_uri": pick("redirect_uri", self.redirect_uri),
            # 活动页那次授权请求本身就没带 scope，这里保持一致
            "scope": pick("scope"),
            "state": pick("state", "STATE"),
            "switch": pick("switch"),
            "from_ptlogin": "1",
            "src": "1",
            "openapi": "_".join(api_ids),
            "g_tk": str(_hash33(p_skey)),
            "auth_time": str(int(time.time() * 1000)),
            "ui": self.ui,
        }

        problems = []
        for update_auth in ("1", "0"):
            form = dict(base, update_auth=update_auth)
            code, reason = self._post_authorize(form, page_url)
            if code:
                return code
            if reason:
                problems.append(reason)

        if problems:
            # 两种 update_auth 都失败时只留一条汇总，免得轨迹被重复信息刷满
            self._trace("自动授权失败：%s" % "；".join(dict.fromkeys(problems))[:120])
        return ""

    def _post_authorize(self, form, page_url):
        """
        提交一次授权表单，返回 (code, reason)；成功时 code 非空。

        浏览器里这是一次普通表单 POST（不是 XHR），所以刻意不带
        X-Requested-With：带上会被当成接口调用，返回体形态也不一样。
        成功时可能是 302 直接回带 code，也可能返回
        {"ret":0,"callback":"https://...&code=..."}，两种都认。
        """
        payload = urllib.parse.urlencode(form).encode("utf-8")
        self.hops.clear()
        headers = self._auth_headers(GRAPH_AUTHORIZE_URL, page_url)
        headers.update({
            "Origin": "https://graph.qq.com",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Content-Type": "application/x-www-form-urlencoded",
        })
        try:
            final_url, body = self._request(GRAPH_AUTHORIZE_URL, data=payload,
                                            timeout=20, headers=headers)
        except QrLoginError as exc:
            return "", "请求失败 %s" % str(exc)[:40]

        code = self._extract_code(final_url)
        if not code:
            for hop in reversed(self.hops):
                code = self._extract_code(hop)
                if code:
                    break
        if code:
            self._trace("自动授权成功（update_auth=%s）" % form.get("update_auth"))
            return code, ""

        text = body.decode("utf-8", "replace")
        code, callback, ret, msg = decode_authorize_body(text)
        if code:
            self._trace("自动授权成功（update_auth=%s）" % form.get("update_auth"))
            return code, ""
        if ret is not None and str(ret) != "0":
            self._authorize_error = (msg or str(ret))[:120]
            return "", "被拒 ret=%s" % ret
        if callback:
            code = self._extract_code(callback)
            if not code:
                try:
                    final_url, _ = self._request(
                        callback, timeout=20,
                        headers=self._auth_headers(callback, page_url))
                    code = self._extract_code(final_url)
                except QrLoginError:
                    code = ""
            if code:
                self._trace("自动授权成功（update_auth=%s）" % form.get("update_auth"))
                return code, ""

        # 兜底：正文里裸的 code=xxx（个别分支用脚本跳转）
        found = re.search(r"[?&]code=([0-9A-Za-z_\-]+)", text)
        if found:
            self._trace("自动授权成功（update_auth=%s）" % form.get("update_auth"))
            return found.group(1), ""

        snippet = re.sub(r"\s+", " ", text).strip()[:50]
        return "", "返回无法识别（%s）" % snippet

    # ------------------------------------------------------------ 第四步：code 换凭证
    def _exchange_code(self, code):
        """把一次性授权 code 换成 openid / access_token / refresh_token。"""
        params = {
            "a": "qcCodeToOpenId",
            "qc_code": code,
            "appid": self.appid,
            "redirect_uri": QC_REDIRECT_BASE,
        }
        _, body = self._request(AMS_LOGIN_URL + "?" + urllib.parse.urlencode(params), timeout=20)
        text = body.decode("utf-8", "replace").strip()

        # 接口偶尔包一层 JSONP：try{cb({...});}catch(e){}
        if text.startswith("try{"):
            start, end = text.find("("), text.rfind(")")
            if start >= 0 and end > start:
                text = text[start + 1:end]
        try:
            result = json.loads(text)
        except ValueError:
            raise QrLoginError("换取账号凭证失败：返回不是合法 JSON（%s）" % text[:160], "exchange")

        if str(result.get("iRet")) != "0":
            self._trace("换取凭证失败：iRet=%s %s" % (result.get("iRet"),
                                                     result.get("sMsg") or ""))
            raise QrLoginError("换取账号凭证失败：%s"
                               % (result.get("sMsg") or "未知错误"), "exchange")

        self.openid = str(result.get("openid") or "")
        self.access_token = str(result.get("access_token") or "")
        self.refresh_token = str(result.get("refresh_token") or "")
        try:
            self.expires_in = int(result.get("expires_in") or 0)
        except (TypeError, ValueError):
            self.expires_in = 0
        if not self.openid or not self.access_token:
            raise QrLoginError("换取账号凭证失败：缺少 openid / access_token", "exchange")

        self.cookie = self._build_cookie()
        self._trace("已拿到 openid / access_token（openid …%s）" % self.openid[-6:])
        self.status = "success"
        self.message = "扫码登录成功"
        self.qr_expires_at = 0.0

    def _build_cookie(self):
        """
        拼出与浏览器复制同构的 Cookie。

        * 域名排序后逐个收：.qq.com 这类通用域优先于 graph.qq.com，
          同名 Cookie 取最通用的那份（uin / skey / p_skey 都在这层）；
        * openid / access_token / appid / acctype 原本不在 Cookie 里，
          是 Milo 登录后由前端写进去的，这里补上 —— ide 接口认的就是它们。
        """
        picked = {}
        for item in sorted(self.jar, key=lambda c: len(c.domain or "")):
            name = item.name
            domain = (item.domain or "").lower()
            if not name or name in picked:
                continue
            if not domain.endswith("qq.com"):
                continue
            # ui 是授权页自己用的埋点标识（浏览器里只写在 graph 域上），
            # 没必要带到活动页请求里
            if name == "ui":
                continue
            picked[name] = item.value or ""

        picked["openid"] = self.openid
        picked["access_token"] = self.access_token
        picked["appid"] = self.appid
        picked["acctype"] = "qc"
        if self.refresh_token:
            picked["refresh_token"] = self.refresh_token
        if self.expires_in:
            picked["expires_time"] = str(int(time.time()) + self.expires_in)

        return "; ".join("%s=%s" % (k, v) for k, v in picked.items() if v != "")

    def drop(self):
        """关闭会话：清空凭证，避免内存里留着别人的 access_token。"""
        self.openid = ""
        self.access_token = ""
        self.refresh_token = ""
        self.cookie = ""
        self.qr_png = b""


# ---------------------------------------------------------------- 会话管理
_SESSIONS = {}
_SESSIONS_LOCK = threading.RLock()


def _gc_locked():
    """清理过期会话，并保证会话数不超过上限（都在锁内调用）。"""
    now = time.time()
    for sid, session in list(_SESSIONS.items()):
        if now - session.updated_at > SESSION_TTL:
            session.drop()
            _SESSIONS.pop(sid, None)
    while len(_SESSIONS) > MAX_SESSIONS:
        oldest = min(_SESSIONS.values(), key=lambda s: s.created_at)
        oldest.drop()
        _SESSIONS.pop(oldest.sid, None)


def create_session(appid=None):
    """
    新建一个扫码会话并返回（已带好二维码）。

    网络失败会抛 QrLoginError，由接口层转成 502 之类的前端提示。
    """
    session = QrSession(appid)
    session.start()
    with _SESSIONS_LOCK:
        _gc_locked()
        _SESSIONS[session.sid] = session
    return session


def get_session(sid):
    """按 id 取会话，过期或不存在返回 None。"""
    if not sid:
        return None
    with _SESSIONS_LOCK:
        _gc_locked()
        return _SESSIONS.get(sid)


def drop_session(sid):
    """主动关闭会话（前端关闭弹窗 / 添加成功后调用）。"""
    with _SESSIONS_LOCK:
        session = _SESSIONS.pop(sid, None)
    if session:
        session.drop()
        return True
    return False


def session_count():
    """当前保留的会话数，调试与自检用。"""
    with _SESSIONS_LOCK:
        return len(_SESSIONS)


# ---------------------------------------------------------------- 命令行自检
def _cli(argv=None):
    """
    扫码链路自检：`python qq_login.py`

    与网页里那套完全相同的代码，好处是把每一步的请求地址、响应状态、
    下发 Cookie 的名字与域名、以及失败原因全打到终端 —— 网页里只显示精简
    轨迹，排查「授权页到底是登录页还是授权页、p_skey 落在哪个域」时用它。

    只读不写：不碰数据库、不创建账号，成功时把拼好的 Cookie 打出来供你手工核对。
    """
    import argparse
    import os
    import tempfile
    import webbrowser

    parser = argparse.ArgumentParser(description="QQ 扫码登录自检（仅打印过程）")
    parser.add_argument("--appid", default=cf.DEFAULT_APPID, help="QQ 互联 appid，默认 CF 活动页的")
    parser.add_argument("--no-open", action="store_true", help="不自动打开二维码图片")
    args = parser.parse_args(argv)

    session = QrSession(args.appid)
    session.debug = True
    try:
        session.start()
    except QrLoginError as exc:
        print("获取二维码失败：%s" % exc)
        return 1

    path = os.path.join(tempfile.gettempdir(), "cfmon-qq-qr.png")
    with open(path, "wb") as fh:
        fh.write(session.qr_png)
    print("\n二维码已保存：%s" % path)
    if not args.no_open:
        try:
            os.startfile(path)                     # Windows：用默认看图工具打开
        except AttributeError:                     # 非 Windows 回退到浏览器
            webbrowser.open("file://" + path)
    print("请用手机 QQ 扫码并在手机上确认（二维码约 2 分钟有效）…\n")

    last = None
    for _ in range(150):                           # 最多等 5 分钟
        snap = session.poll()
        line = "%s %s" % (snap["status"], snap["message"])
        if line != last:
            print("[%s] %s" % (time.strftime("%H:%M:%S"), line))
            for item in snap["trace"]:
                print("      · %s" % item)
            last = line
        if snap["status"] in ("success", "failed", "expired"):
            if snap["status"] == "success":
                print("\n登录成功，Cookie 如下：\n%s\n" % snap["cookie"])
                return 0
            return 1
        time.sleep(2)

    print("等待超时，请重新运行")
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
