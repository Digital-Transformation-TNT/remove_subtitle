"""
vmake_client.py
Tự động hoá trang https://vmake.ai/video-watermark-remover bằng Playwright.

Trang là Next.js SPA: ô input[type=file] được JS dựng sau khi tải xong, và khu
vực upload hiển thị các nhãn "Drag / Paste / Click", "Upload", "Batch upload",
"Or import from link". Vì vậy phần upload ở đây:
  1) Chờ trang ổn định (networkidle) rồi DÒ input[type=file] tới khi xuất hiện.
  2) Nếu vẫn không có input, bấm nút "Upload" và bắt hộp chọn file (file chooser).

Phần bấm nút giữa (Text/Caption -> Apply) khó đoán theo thời gian nên mặc định để
CHẾ ĐỘ BÁN TỰ ĐỘNG ("semi"): tool tự upload + tự lưu file tải về, bạn chỉ bấm vài
nút trên cửa sổ trình duyệt. Chế độ "auto" cố bấm hộ (thử nghiệm).

Nếu site đổi giao diện, chỉnh các hằng bên dưới.
"""

import json
import os
import re
import sys
import time


def _use_bundled_browsers():
    """
    Khi chạy bản .exe có NHÚNG Chromium: trỏ Playwright tới trình duyệt đóng gói
    (thư mục `ms-playwright/` trong gói) để máy đích CHƯA cài Chrome vẫn chạy được.
    Không ghi đè nếu người dùng đã tự đặt PLAYWRIGHT_BROWSERS_PATH.
    """
    base = getattr(sys, "_MEIPASS", None)
    if not base or os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return
    bdir = os.path.join(base, "ms-playwright")
    if os.path.isdir(bdir):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = bdir


UPLOAD_URL = "https://vmake.ai/video-watermark-remover/upload"
EDITOR_URL = "https://vmake.ai/video-watermark-remover/editor"

# Thư mục profile Chrome bền (cookie/lịch sử thật như người dùng — đỡ bị nhận
# diện là automation so với profile trắng mỗi lần).
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".tnt_video_tool", "chrome_profile")

FILE_INPUT_SELECTOR = 'input[type="file"]'

# Nhãn nút (thử lần lượt, không phân biệt hoa thường)
UPLOAD_BUTTON_TEXTS = ["Upload", "Drag", "Click", "Tải lên", "Chọn"]
# Các loại xoá ở tab "Auto" của vmake. Người dùng chọn trên giao diện app;
# loại đang chọn được truyền vào process_videos qua tham số `removal_type`.
REMOVAL_TYPES = ["Smart", "Subtitle", "Watermark"]   # 'Passerby' đã bỏ (không dùng được)
# Nút tải MIỄN PHÍ: "Download 5s preview video". Khớp riêng chữ "preview" để
# KHÔNG bấm nhầm "Download full video" (bản trả phí).
DOWNLOAD_PREVIEW_TEXTS = ["preview"]
# Nút đồng ý cookie / popup hay gặp
DISMISS_TEXTS = ["Accept", "Agree", "Got it", "OK", "Đồng ý", "Allow all", "Accept all"]

# Nhãn nút TRẢ PHÍ cần TRÁNH bấm nhầm (mất tiền / tải sai bản). Nút free là
# "Download ... preview"; các nhãn dưới đây là bản trả phí/nâng cấp -> BỎ QUA.
PAID_DOWNLOAD_RX = re.compile(
    r"\bfull\b|no[\s-]*watermark|1080|\bhd\b|\bpro\b|upgrade|unlock|\b4k\b|premium", re.I
)
# Dấu hiệu popup ĐĂNG NHẬP / TRẢ PHÍ chặn tải free khi chạy ẩn danh. Khi bấm
# Download mà KHÔNG ra file rồi thấy các chữ này -> vmake yêu cầu đăng nhập.
LOGIN_WALL_RX = re.compile(
    r"sign\s*in|sign\s*up|log\s*in|create\s*(an\s*)?account|upgrade|go\s*pro|"
    r"subscribe|đăng\s*nh[aậ]p|đăng\s*k[yý]",
    re.I,
)


class LoginRequired(RuntimeError):
    """vmake CHẶN tải free ẩn danh (hiện popup đăng nhập/trả phí) — cần đăng nhập.

    Ném ra khi bấm Download nhưng không tải được và trên trang xuất hiện popup
    đăng nhập/nâng cấp. Dừng cả mẻ với thông báo rõ để người dùng ĐĂNG NHẬP thay
    vì lặp vô hạn 'xử lý xong nhưng không tải về'.
    """

# User-Agent thật (tránh "HeadlessChrome" khiến vmake dễ chặn khi chạy ẩn).
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class VmakeBlocked(LoginRequired):
    """Bấm Apply mà vmake cứ bật popup mời mua gói, kể cả khi chỉ chạy 1 video."""



def _build_launch_args(headless):
    """
    Cờ Chromium. `headless=True` ở đây nghĩa là CHẠY ẨN kiểu 'new headless'
    (--headless=new) trên FULL Chromium:
      * KHÔNG có cửa sổ OS -> KHÔNG có khái niệm 'minimize' -> requestAnimationFrame/
        WebGL của vmake KHÔNG bị Chrome bóp khi người dùng thu nhỏ / đi làm việc khác.
        Đây là fix GỐC cho lỗi "đợi lâu" khi minimize (kể cả Win+D show desktop).
      * Dùng full Chromium + '--headless=new' (KHÔNG phải headless-shell phần mềm mặc
        định của Playwright) nên VẪN chạy được GPU -> xử lý NHANH; máy thiếu GPU thì
        tự lui về WebGL phần mềm (SwiftShader) -> vẫn chạy, chỉ chậm hơn.
    """
    args = [
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        # Thêm IntensiveWakeUpThrottling + occlusion: chống "ngủ" mạnh hơn khi tool
        # bị thu nhỏ / chạy nền (cả ẩn lẫn hiện trình duyệt).
        "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling",
        "--disable-blink-features=AutomationControlled",
        "--disable-ipc-flooding-protection",
    ]
    if headless:
        args += [
            "--headless=new",          # chạy ẩn kiểu mới trên FULL Chromium (còn GPU)
            "--use-gl=angle",          # ANGLE -> D3D11 (GPU thật) trên Windows -> nhanh
            "--ignore-gpu-blocklist",  # cho dùng GPU kể cả khi bị blocklist
            "--enable-unsafe-swiftshader",  # thiếu GPU -> lui về WebGL phần mềm (vẫn chạy)
        ]
    return args


def _launch_browser(p, headless, proxy=None):
    """
    Mở trình duyệt — ưu tiên CHROME THẬT (channel='chrome') cho vân tay giống
    người dùng (khó bị vmake nhận diện là bot hơn Chromium đóng gói). Nếu máy
    không có Chrome thì dùng Chromium đóng gói. `proxy` (dict Playwright) nếu có.

    LƯU Ý: LUÔN để Playwright headless=False. Chế độ ẩn được thực hiện bằng cờ
    '--headless=new' trong args (full Chromium + GPU), KHÔNG dùng headless-shell
    phần mềm mặc định của Playwright (không GPU -> chậm, dễ timeout với vmake).
    """
    kw = dict(headless=False, args=_build_launch_args(headless))
    if proxy:
        kw["proxy"] = proxy
    try:
        return p.chromium.launch(channel="chrome", **kw)
    except Exception:
        return p.chromium.launch(**kw)


def _parse_proxy(raw):
    """
    Chuyển 1 dòng proxy thành dict cho Playwright, hoặc None nếu rỗng/sai.
    Hỗ trợ: host:port | host:port:user:pass | scheme://[user:pass@]host:port
    (scheme = http/https/socks5; mặc định http).
    """
    s = (raw or "").strip()
    if not s or s.startswith("#"):
        return None
    scheme = "http"
    user = pwd = None
    if "://" in s:
        sc, s = s.split("://", 1)
        scheme = (sc.strip().lower() or "http")
    if "@" in s:
        cred, s = s.rsplit("@", 1)
        if ":" in cred:
            user, pwd = cred.split(":", 1)
        else:
            user = cred
    parts = s.split(":")
    if user is None and len(parts) == 4:        # host:port:user:pass
        host, port, user, pwd = parts
    elif len(parts) >= 2:
        host, port = parts[0], parts[1]
    else:
        return None
    host, port = host.strip(), port.strip()
    if not host or not port.isdigit():
        return None
    proxy = {"server": f"{scheme}://{host}:{port}"}
    if user:
        proxy["username"] = user
    if pwd:
        proxy["password"] = pwd
    return proxy


def _port_open(host, port, timeout=1.5):
    """Kiểm tra có dịch vụ đang lắng nghe ở host:port (để biết Tor đã chạy chưa)."""
    import socket
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _tor_newnym(control_port=9051, password=None, host="127.0.0.1"):
    """
    Yêu cầu Tor đổi mạch (exit IP mới) qua control port — SIGNAL NEWNYM.
    Hỗ trợ auth: mật khẩu -> null -> cookie (dạng thường). Trả về (ok, thông tin).
    """
    import socket
    import binascii
    import re as _re
    try:
        s = socket.create_connection((host, int(control_port)), timeout=5)
        s.settimeout(5)

        def cmd(b):
            s.sendall(b)
            return s.recv(2048)

        authed = False
        if password:
            authed = b"250" in cmd(f'AUTHENTICATE "{password}"\r\n'.encode())
        if not authed:
            authed = b"250" in cmd(b"AUTHENTICATE\r\n")          # null auth
        if not authed:
            pr = cmd(b"PROTOCOLINFO 1\r\n")                      # cookie auth
            m = _re.search(rb'COOKIEFILE="([^"]+)"', pr)
            if m:
                path = m.group(1).decode("utf-8", "ignore").encode().decode("unicode_escape")
                with open(path, "rb") as f:
                    cookie = binascii.hexlify(f.read()).decode()
                authed = b"250" in cmd(f"AUTHENTICATE {cookie}\r\n".encode())
        if not authed:
            s.close()
            return False, "xác thực control port thất bại (đặt HashedControlPassword hoặc CookieAuthentication)"

        ok = b"250" in cmd(b"SIGNAL NEWNYM\r\n")
        try:
            s.sendall(b"QUIT\r\n")
        except Exception:
            pass
        s.close()
        return ok, ("ok" if ok else "NEWNYM bị từ chối")
    except Exception as e:
        return False, str(e)


def _launch_persistent(p, headless, profile_dir=PROFILE_DIR):
    """
    Mở Chrome THẬT với profile BỀN (persistent) — cookie/lịch sử tích luỹ như một
    người dùng bình thường, giống trình duyệt bạn tự mở hơn là profile trắng tinh
    của automation. Trả về context (context.pages[0] là trang sẵn có).
    """
    os.makedirs(profile_dir, exist_ok=True)
    kw = dict(
        headless=headless,
        args=_build_launch_args(headless),
        accept_downloads=True,
        viewport={"width": 1366, "height": 900},
        locale="en-US",
    )
    if headless:
        kw["user_agent"] = USER_AGENT
    try:
        return p.chromium.launch_persistent_context(profile_dir, channel="chrome", **kw)
    except Exception:
        return p.chromium.launch_persistent_context(profile_dir, **kw)


def _new_context(browser, session_path=None, headless=False):
    """Tạo context; nếu có file session đã lưu thì nạp để GIỮ trạng thái đăng nhập."""
    kw = dict(
        accept_downloads=True,
        viewport={"width": 1366, "height": 900},
        locale="en-US",
    )
    # Chỉ ÉP User-Agent khi chạy ẩn (Chromium ẩn có UA 'HeadlessChrome' dễ bị chặn).
    # Khi chạy hiện bằng Chrome thật, để UA GỐC cho khớp vân tay (tránh lệch version).
    if headless:
        kw["user_agent"] = USER_AGENT
    if session_path and os.path.exists(session_path):
        kw["storage_state"] = session_path
    return browser.new_context(**kw)


# JS ghi đè Visibility API: ép trang LUÔN báo "visible"/"focused" và NUỐT sự kiện
# visibilitychange/blur. vmake xử lý video phía client bằng requestAnimationFrame/
# WebGL — mặc định Chrome DỪNG rAF khi tab ẩn/minimize -> % xử lý đứng im, phải
# ngồi nhìn mới chạy. Patch này (kèm CDP focus emulation) khiến chạy nền vẫn chạy.
_VISIBILITY_PATCH = r"""
(() => {
  try {
    Object.defineProperty(document, 'visibilityState', {get: () => 'visible', configurable: true});
    Object.defineProperty(document, 'webkitVisibilityState', {get: () => 'visible', configurable: true});
    Object.defineProperty(document, 'hidden', {get: () => false, configurable: true});
    Object.defineProperty(document, 'webkitHidden', {get: () => false, configurable: true});
    document.hasFocus = () => true;
    const swallow = (e) => { e.stopImmediatePropagation(); };
    for (const ev of ['visibilitychange', 'webkitvisibilitychange', 'blur']) {
      window.addEventListener(ev, swallow, true);
      document.addEventListener(ev, swallow, true);
    }
  } catch (e) {}
})();
"""


def _harden_page(context, page, log):
    """
    Chống Chrome "bóp" trang khi cửa sổ mất focus / bị minimize / bị che.

    Các cờ launch chỉ trị timer-throttling & occlusion; chúng KHÔNG ép được
    document.visibilityState -> khi minimize, trang thành 'hidden' và
    requestAnimationFrame ngừng, làm vmake đứng % xử lý. Ở đây:
      1) Nạp init-script ghi đè Visibility API (chạy trước mọi lần điều hướng).
      2) CDP Emulation.setFocusEmulationEnabled -> renderer coi trang LUÔN focus
         (giữ rAF chạy nền). Page.setWebLifecycleState('active') chống freeze.
    Nhờ vậy KHÔNG cần ngồi nhìn cửa sổ, xử lý vẫn chạy đúng tốc độ.
    """
    try:
        page.add_init_script(_VISIBILITY_PATCH)
    except Exception:
        pass
    try:
        cdp = context.new_cdp_session(page)
        cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        try:
            cdp.send("Page.setWebLifecycleState", {"state": "active"})
        except Exception:
            pass
        log("  Đã bật chống-throttle (focus emulation) — minimize/chạy nền vẫn xử lý.")
    except Exception as e:
        log(f"  (Không bật được focus emulation, có thể phải để cửa sổ hiện: {e})")


def _wait_dom_ready(page, timeout_ms=15000):
    """
    Chờ SPA dựng xong ô upload — THAY cho networkidle. vmake là Next.js có
    websocket/analytics nên networkidle gần như không bao giờ đạt -> luôn chờ phí
    trọn 20s mỗi lần mở trang. Chờ đúng selector nhanh & chắc hơn nhiều.
    """
    try:
        page.wait_for_selector(FILE_INPUT_SELECTOR, state="attached", timeout=timeout_ms)
    except Exception:
        pass


def _interruptible_sleep(seconds, should_stop, log=None, label=None):
    if seconds <= 0:
        return
    if log and label:
        log(f"  {label} {seconds:.1f}s…")
    end = time.time() + seconds
    while time.time() < end:
        if should_stop():
            return
        time.sleep(0.2)


def _dismiss_overlays(page, log):
    """Bấm tắt banner cookie/popup nếu có (không bắt buộc)."""
    for t in DISMISS_TEXTS:
        try:
            loc = page.get_by_role("button", name=re.compile(rf"^{re.escape(t)}$", re.I))
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=2000)
                log(f"  Đã đóng popup: {t}")
                return
        except Exception:
            pass


# Popup QUẢNG CÁO / MỜI MUA GÓI của vmake tự bật lên giữa chừng và CHE cả trang ->
# mọi cú bấm Download/xoá card bị chặn ("… intercepts pointer events") -> 0 đoạn tải
# về được. Đã gặp: ant-modal (banner Halloween/Black Friday) và popup bảng giá
# "Plus / Pro / Max – Subscribe Now" (12/2026). Nhận diện theo ĐẶC ĐIỂM chứ không
# theo tên class (vmake đổi giao diện liên tục):
#   - ant-modal đang hiện: luôn coi là popup che (như trước);
#   - khung modal/dialog/popup khác: phải NỔI (position fixed), to (>=30% màn hình),
#     đang nằm TRÊN CÙNG ở giữa khung, và có chữ kiểu bán hàng (subscribe, upgrade,
#     $9.99, /mo, offer…) -> KHÔNG đụng hộp thoại chức năng (vd xác nhận xoá).
# Đánh dấu bằng data-tnt-promo để Python bấm nút × / ẩn đúng cái đó.
_JS_MARK_PROMO_MODALS = r"""() => {
  const vw = innerWidth, vh = innerHeight;
  const RX = /subscribe|upgrade|pricing|\bplans?\b|\boffer\b|discount|\bsale\b|trial|credits|\/\s?mo\b|\$\s?\d/i;
  const vis = e => { const s = getComputedStyle(e);
    return s.display !== 'none' && s.visibility !== 'hidden' && +s.opacity !== 0; };
  document.querySelectorAll('[data-tnt-promo]').forEach(e => e.removeAttribute('data-tnt-promo'));
  document.querySelectorAll('[data-tnt-promo-root]').forEach(e => e.removeAttribute('data-tnt-promo-root'));
  const SEL = '.ant-modal-wrap, [role="dialog"], [aria-modal="true"], [class*="modal" i], [class*="dialog" i], [class*="popup" i]';
  const out = [], roots = new Set();
  for (const el of document.querySelectorAll(SEL)) {
    if (el.closest('header, nav') || !vis(el)) continue;
    // Khung CHỨA card/ô upload = bố cục trang chính, không phải popup.
    if (!el.closest('.ant-modal-wrap') &&
        (el.closest('div[class*="task-card--"]') ||
         el.querySelector('div[class*="task-card--"], input[type="file"]'))) continue;
    const r = el.getBoundingClientRect();
    if (r.width < vw * 0.3 || r.height < vh * 0.3) continue;
    let root = null;
    for (let f = el; f && f !== document.body; f = f.parentElement)
      if (getComputedStyle(f).position === 'fixed') root = f;   // tổ tiên fixed NGOÀI CÙNG
    if (!root || roots.has(root)) continue;
    const ant = !!el.closest('.ant-modal-wrap');
    if (!ant) {
      const txt = (el.innerText || '').replace(/\s+/g, ' ');
      if (!RX.test(txt)) continue;
      const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      if (!top || !root.contains(top)) continue;               // bị cái khác đè -> không phải popup nổi
      // Tìm khung hộp NHỎ NHẤT còn >=30% màn hình bên trong (để dò nút × ở góc).
      let box = el;
      for (const c of el.querySelectorAll(SEL)) {
        const cr = c.getBoundingClientRect();
        if (cr.width >= vw * 0.3 && cr.height >= vh * 0.3 && cr.width * cr.height <
            box.getBoundingClientRect().width * box.getBoundingClientRect().height) box = c;
      }
      el.setAttribute('data-tnt-promo', 'box');
      box.setAttribute('data-tnt-promo', 'box');
    }
    roots.add(root);
    // Giữ app an toàn: chỉ ẩn cả root khi nó KHÔNG chứa card/ô upload của trang chính.
    const safe = !root.querySelector('div[class*="task-card--"], input[type="file"]');
    root.setAttribute('data-tnt-promo-root', safe ? 'safe' : 'unsafe');
    out.push({ant, text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60)});
  }
  return out;
}"""

# Toạ độ nút × của popup đã đánh dấu: ưu tiên phần tử có class/aria "close"; không có
# thì nút CHỈ CÓ ICON (không chữ, nhỏ) nằm ở GÓC TRÊN-PHẢI của khung hộp.
_JS_PROMO_CLOSE_POINTS = r"""() => {
  const pts = [];
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 4 && r.height > 4 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const center = e => { const r = e.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; };
  for (const root of document.querySelectorAll('[data-tnt-promo-root]')) {
    let best = [...root.querySelectorAll('.ant-modal-close, [class*="close" i], [aria-label*="close" i]')]
      .filter(e => vis(e) && e.getBoundingClientRect().width <= 80 && !(e.innerText || '').trim().match(/\w{3,}/));
    if (!best.length) {
      const boxes = [...root.querySelectorAll('[data-tnt-promo="box"]')];
      if (root.matches('[data-tnt-promo="box"]')) boxes.push(root);
      for (const b of boxes) {
        const br = b.getBoundingClientRect();
        const icons = [...b.querySelectorAll('button, [role="button"], svg, span, div, i')].filter(e => {
          if (!vis(e)) return false;
          const r = e.getBoundingClientRect();
          if (r.width > 64 || r.height > 64) return false;
          const t = (e.innerText || '').trim();
          if (t && !/^[×✕✖xX]$/.test(t)) return false;
          const [cx, cy] = center(e);
          return br.right - cx < 120 && cy - br.top < 120 && cx > br.left + br.width / 2;
        });
        // góc trên-phải nhất
        icons.sort((a, c) => (center(c)[0] - center(c)[1]) - (center(a)[0] - center(a)[1]));
        if (icons.length) { best = [icons[0]]; break; }
      }
    }
    if (best.length) pts.push(center(best[0]));
  }
  return pts;
}"""

_JS_HIDE_PROMO_MODALS = r"""() => {
  for (const root of document.querySelectorAll('[data-tnt-promo-root]')) {
    const ant = root.closest('.ant-modal-root') || root.querySelector('.ant-modal-wrap');
    if (ant) {
      (root.closest('.ant-modal-root') || root).style.setProperty('display', 'none', 'important');
      continue;
    }
    if (root.getAttribute('data-tnt-promo-root') === 'safe')
      root.style.setProperty('display', 'none', 'important');
    else
      root.querySelectorAll('[data-tnt-promo]').forEach(
        e => e.style.setProperty('display', 'none', 'important'));
  }
  for (const m of document.querySelectorAll('.ant-modal-mask'))
    m.style.setProperty('display', 'none', 'important');
}"""


def _promo_modals(page):
    try:
        return page.evaluate(_JS_MARK_PROMO_MODALS) or []
    except Exception:
        return []


def _close_blocking_modals(page, log):
    """
    Đóng mọi popup quảng cáo/mời mua gói đang che trang: bấm nút × -> Esc -> cùng
    lắm ẨN bằng JS. Chỉ gọi GIỮA các thao tác (không gọi lúc đang xoá card) để khỏi
    đóng nhầm hộp xác nhận. Trả về True nếu đã đóng được ít nhất 1 popup.
    """
    found = _promo_modals(page)
    if not found:
        return False
    txt = found[0].get("text") or ""
    for how in ("x", "esc", "js"):
        try:
            if how == "x":
                pts = page.evaluate(_JS_PROMO_CLOSE_POINTS) or []
                if not pts:
                    continue
                for x, y in pts:
                    page.mouse.click(x, y)
                    page.wait_for_timeout(150)
            elif how == "esc":
                page.keyboard.press("Escape")
            else:
                page.evaluate(_JS_HIDE_PROMO_MODALS)
            page.wait_for_timeout(400)
            if not _promo_modals(page):
                log(f"  Đã đóng popup che trang của vmake{f' (“{txt}”)' if txt else ''}"
                    f"{' [ẩn bằng JS]' if how == 'js' else ''}.")
                return True
        except Exception:
            continue
    return False


def _click_through(page, el, log, timeout_ms=3000):
    """Bấm el; bị popup che -> đóng popup rồi bấm lại, cùng lắm bấm bằng JS (xuyên lớp phủ)."""
    try:
        el.click(timeout=timeout_ms)
        return
    except Exception:
        pass
    _close_blocking_modals(page, log)
    try:
        el.click(timeout=timeout_ms)
    except Exception:
        el.dispatch_event("click")


def _click_first_text(page, texts, log, timeout_ms=8000):
    """Thử bấm phần tử đầu tiên khớp 1 trong các chuỗi (button role hoặc text)."""
    for t in texts:
        pat = re.compile(rf"\b{re.escape(t)}\b", re.I)
        try:
            loc = page.get_by_role("button", name=pat)
            if loc.count() > 0:
                loc.first.click(timeout=timeout_ms)
                log(f"  Đã bấm nút: {t}")
                return True
        except Exception:
            pass
        try:
            loc = page.get_by_text(pat)
            if loc.count() > 0:
                loc.first.click(timeout=timeout_ms)
                log(f"  Đã bấm: {t}")
                return True
        except Exception:
            pass
    return False


def _upload_via_input(page, src, log, should_stop, timeout=25):
    """Dò input[type=file] (kể cả ẩn) rồi set file trực tiếp."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if should_stop():
            return False
        try:
            if page.locator(FILE_INPUT_SELECTOR).count() > 0:
                page.locator(FILE_INPUT_SELECTOR).first.set_input_files(src)
                log("  Đã nạp file vào input[type=file].")
                return True
        except Exception:
            pass
        page.wait_for_timeout(500)
    return False


def _upload_via_button(page, src, log):
    """Bấm nút Upload và bắt hộp chọn file (file chooser)."""
    for label in UPLOAD_BUTTON_TEXTS:
        try:
            target = page.get_by_text(re.compile(rf"\b{re.escape(label)}\b", re.I)).first
            if target.count() == 0:
                continue
            with page.expect_file_chooser(timeout=8000) as fc:
                target.click()
            fc.value.set_files(src)
            log(f"  Đã upload qua nút '{label}'.")
            return True
        except Exception:
            continue
    return False


def _clear_existing_tasks(page, log, max_clear=12):
    """
    XOÁ HẾT task cũ còn sót trong phiên (do đăng nhập giữ lại, hoặc lần trước lỗi
    nhưng vmake vẫn xử lý xong ở server) TRƯỚC khi upload đoạn mới.

    Nếu không dọn, có thể tồn tại 2 task: cái cũ đã xong (nút Download sẵn) và cái
    mới chưa xong -> tool vớ nhầm nút Download của cái cũ -> tải sai. Dọn sạch để
    chỉ còn đúng 1 task của đoạn đang xử lý.
    """
    cleared = 0
    for _ in range(max_clear):
        try:
            loc = page.locator('div[class*="close-btn"]:has([class*="vmake-delete-icon"])')
            if loc.count() == 0 or not loc.first.is_visible():
                break
            loc.first.click(timeout=2500)
            cleared += 1
            page.wait_for_timeout(700)
            _click_first_text(page, ["Delete", "Confirm", "Yes", "Xoá", "Xóa"],
                              log, timeout_ms=1200)
            page.wait_for_timeout(400)
        except Exception:
            break
    if cleared:
        log(f"  Đã dọn {cleared} task cũ còn sót trước khi upload.")
    return cleared


def _upload(page, src, log, should_stop, first=True):
    """
    Nạp 1 đoạn lên vmake (cùng MỘT phiên trình duyệt cho mọi đoạn).

    first=True : đoạn đầu — mở trang upload rồi nạp file.
    first=False: đoạn kế tiếp — vmake đang ở editor và có sẵn nút "Upload" để
                 nạp video mới, nên ưu tiên bấm nút đó (thay video cũ).
    Trả về True nếu thành công.
    """
    if first:
        page.goto(UPLOAD_URL, wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        _dismiss_overlays(page, log)
        # Chờ phiên đăng nhập khôi phục task cũ (nếu có) rồi DỌN SẠCH trước khi up.
        page.wait_for_timeout(1200)
        _clear_existing_tasks(page, log)
        # Trang upload: ô input đáng tin cậy hơn, thử trước rồi tới nút.
        if _upload_via_input(page, src, log, should_stop):
            return True
        if _upload_via_button(page, src, log):
            return True
        raise RuntimeError(
            "Không tìm thấy ô upload trên trang vmake (selector có thể đã đổi)."
        )

    # Đoạn kế tiếp: dùng nút Upload trên editor để nạp video mới.
    _dismiss_overlays(page, log)
    if _upload_via_button(page, src, log):
        return True
    if _upload_via_input(page, src, log, should_stop, timeout=10):
        return True
    # Không thấy nút trên editor -> quay lại mở trang upload như đoạn đầu.
    log("  Không thấy nút Upload trên editor — mở lại trang upload.")
    return _upload(page, src, log, should_stop, first=True)


def _try_auto_flow(page, log, removal_type="Smart"):
    """
    Chọn loại xoá ở tab 'Auto' (Smart/Subtitle/Watermark/Passerby).

    Giao diện vmake KHÔNG có nút Apply riêng — chọn loại xong là bấm thẳng
    'Download ... preview' (xử lý nằm ở bước _auto_download). Vì các thẻ chọn
    render hơi chậm, chờ thẻ hiện rồi mới bấm; khớp đúng tên (anchored) để khỏi
    bấm nhầm chữ khác trên trang (ví dụ 'Remove'/'Remover').
    """
    page.wait_for_timeout(1500)
    # vmake mặc định đã chọn sẵn "Smart" -> không cần bấm gì.
    if str(removal_type).strip().lower() == "smart":
        log("  'Smart' đã được chọn sẵn — không cần bấm.")
        return
    pat = re.compile(rf"^\s*{re.escape(removal_type)}\s*$", re.I)
    try:
        loc = page.get_by_text(pat).first
        loc.wait_for(state="visible", timeout=12000)
        loc.click(timeout=5000)
        log(f"  Đã chọn loại xoá: {removal_type}")
    except Exception:
        log(f"  (Không tìm thấy mục '{removal_type}' — dùng mặc định Smart)")


def _find_preview_button(page):
    """
    Tìm nút tải BẢN PREVIEW (free): "Download 5s preview video".

    Duyệt mọi element có chữ "download": bỏ nút "full video" (trả phí), ưu tiên
    nút có "preview", chỉ lấy element đang HIỂN THỊ. Trả về element hoặc None.
    """
    try:
        loc = page.get_by_text(re.compile(r"download", re.I))
        n = loc.count()
    except Exception:
        return None

    fallback = None
    for i in range(n):
        try:
            el = loc.nth(i)
            if not el.is_visible():
                continue
            txt = (el.inner_text() or "").lower()
        except Exception:
            continue
        if "full" in txt:          # bỏ nút trả phí "Download full video"
            continue
        if "preview" in txt:       # đúng nút preview (free)
            return el
        if fallback is None:       # dự phòng: nút "download" đầu tiên không phải full
            fallback = el
    return fallback


def _click_download_preview(page, log, timeout_ms=4000):
    """Bấm nút tải bản preview (free). Trả về True nếu bấm được."""
    el = _find_preview_button(page)
    if el is None:
        return False
    try:
        el.click(timeout=timeout_ms)
        log("  Đã bấm nút Download (preview).")
        return True
    except Exception:
        return False


def _valid_video(path):
    """File tải về có hợp lệ không (không rỗng/hỏng). Dùng ffprobe nếu có."""
    try:
        if os.path.getsize(path) < 2048:   # < 2KB chắc chắn hỏng/rỗng
            return False
    except OSError:
        return False
    import shutil
    import subprocess
    try:
        from video_utils import find_binary
        ff = find_binary("ffprobe")           # ưu tiên ffprobe đóng gói trong .exe
    except Exception:
        ff = shutil.which("ffprobe")
    if not ff:
        return True   # không có ffprobe -> tạm chấp nhận theo dung lượng
    try:
        out = subprocess.run(
            [ff, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return float((out.stdout or "0").strip() or 0) > 0.2
    except Exception:
        return True   # ffprobe trục trặc -> không chặn oan


def _auto_download(page, dst, log, timeout, should_stop):
    """
    Tải bản preview (free) và CHỜ TẢI XONG mới trả về.

    Bước 1: chờ vmake xử lý xong tới khi nút 'Download ... preview' HIỆN (đoạn
            ngắn thường ~20s). Nếu sau ~90s vẫn chưa hiện -> coi như vmake không
            xử lý (nhiều khả năng hết lượt free theo IP) và báo lỗi sớm.
    Bước 2: bấm nút trong MỘT cửa sổ expect_download dài để chắc chắn bắt được
            sự kiện tải và đợi file tải xong (không bị lỡ như cách cũ).
    """
    deadline = time.time() + timeout
    log("  Chờ vmake xử lý & nút 'Download preview' hiện…")
    proc_cap = min(deadline, time.time() + 90)
    while time.time() < proc_cap:
        if should_stop():
            return
        if _find_preview_button(page) is not None:
            break
        _interruptible_sleep(2.0, should_stop)
    else:
        raise RuntimeError(
            "Không thấy nút 'Download preview' (vmake chưa xử lý — có thể đã hết "
            "lượt free theo IP)."
        )

    # Đã thấy nút -> bấm và chờ TẢI XONG trong 1 cửa sổ duy nhất.
    log("  Đã thấy nút Download — bấm và chờ tải về xong…")
    remaining_ms = int(max(15, deadline - time.time()) * 1000)
    with page.expect_download(timeout=remaining_ms) as dl_info:
        if not _click_download_preview(page, log):
            raise RuntimeError("Bấm nút 'Download preview' thất bại.")
    download = dl_info.value
    download.save_as(dst)
    if not _valid_video(dst):
        try:
            os.remove(dst)   # xoá file hỏng để đoạn này được up & xử lý lại
        except OSError:
            pass
        raise RuntimeError("File tải về rỗng/hỏng — sẽ đổi IP & xử lý lại đoạn này.")
    log(f"  Đã tải về: {os.path.basename(dst)}")


def _delete_task(page, log, fname=None):
    """
    Sau khi tải xong: XOÁ task trên vmake để lần mở trình duyệt sau KHÔNG nạp lại
    video cũ đã xử lý (nguyên nhân gây lặp lại đoạn cũ khi dùng profile bền).

    Nút xoá ("delete the task") hiện khi rê chuột vào tên file. Sau khi xoá, trang
    quay lại màn upload ban đầu.
    """
    # Rê chuột vào tên file để chắc nút xoá hiện.
    if fname:
        try:
            nm = page.get_by_text(fname, exact=False).first
            if nm.count() > 0:
                nm.scroll_into_view_if_needed(timeout=2000)
                nm.hover(timeout=2500)
                page.wait_for_timeout(400)
        except Exception:
            pass

    # Nút xoá là ICON trong <div class="...close-btn"><span class="vmake-delete-icon">.
    # Bấm vào DIV CHA (handler nằm ở div) cho chắc; ưu tiên div chứa icon xoá.
    selectors = [
        'div[class*="close-btn"]:has([class*="vmake-delete-icon"])',
        '[class*="vmake-delete-icon"]',
        'div[class*="close-btn"]',
    ]
    btn = None
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                btn = loc.first
                break
        except Exception:
            continue
    if btn is None:
        log("  (Không thấy nút xoá task — bỏ qua)")
        return False

    def _task_gone():
        try:
            if fname:
                return page.get_by_text(fname, exact=False).count() == 0
        except Exception:
            pass
        return False

    # Thử lần lượt: click thường -> click force -> dispatch JS; KIỂM CHỨNG đã xoá.
    for how in ("click", "force", "js"):
        try:
            if how == "click":
                btn.hover(timeout=2000)
                btn.click(timeout=3000)
            elif how == "force":
                btn.click(force=True, timeout=3000)
            else:
                btn.dispatch_event("click")
        except Exception:
            continue
        page.wait_for_timeout(900)
        # Có thể hiện hộp xác nhận -> đồng ý.
        _click_first_text(page, ["Delete", "Confirm", "Yes", "Xoá", "Xóa"], log, timeout_ms=1500)
        page.wait_for_timeout(500)
        if _task_gone():
            log("  Đã xoá task (về màn upload).")
            return True

    log("  (Đã thử bấm xoá nhưng task có vẻ vẫn còn — báo lại để chỉnh selector)")
    return False


def _process_one(page, src, dst, mode, removal_type, log, timeout, should_stop, first=True):
    if not _upload(page, src, log, should_stop, first=first):
        return
    log("  Upload xong, chờ trang dựng trình sửa…")
    # Xác nhận editor đã nạp ĐÚNG đoạn vừa upload (tránh tải nhầm đoạn cũ).
    fname = os.path.basename(src)
    try:
        page.get_by_text(fname).first.wait_for(timeout=15000)
        log(f"  Trình sửa đã nạp đúng file: {fname}")
    except Exception:
        # Editor không hiện đúng đoạn vừa up -> nhiều khả năng nạp nhầm video cũ
        # (carryover) hoặc upload lỗi. Báo lỗi để vòng ngoài ĐỔI IP & xử lý lại
        # đúng đoạn này (không tải nhầm video cũ).
        raise RuntimeError(
            f"Editor không hiện đúng file '{fname}' (nghi nạp nhầm video cũ / "
            "upload lỗi) — sẽ đổi IP & xử lý lại đoạn này."
        )
    _dismiss_overlays(page, log)

    if mode == "auto":
        _try_auto_flow(page, log, removal_type)
        _auto_download(page, dst, log, timeout, should_stop)
        # Tải xong -> xoá task để lần sau không bị nạp lại video cũ đã xử lý.
        if os.path.exists(dst):
            _delete_task(page, log, fname)
    else:
        # Bán tự động: người dùng tự bấm Text/Caption -> Apply -> Download.
        log("  >>> Trên trình duyệt: chọn Text/Caption -> Apply -> Download")
        with page.expect_download(timeout=int(timeout * 1000)) as dl_info:
            pass
        download = dl_info.value
        download.save_as(dst)


# Nút "Log in / Sign in" còn hiện ở THANH TRÊN = CHƯA đăng nhập. Đăng nhập xong
# vmake thay nó bằng ảnh đại diện. Chỉ xét phần đầu trang (top < 200px) và chữ
# NGẮN, khớp NGUYÊN CẢ CÂU, để không dính chữ "log in" nằm trong đoạn văn/quảng cáo.
_JS_HEADER_LOGIN_BUTTON = r"""() => {
  const rx = /^(log\s*in|sign\s*in|login|sign\s*up|đăng\s*nhập|đăng\s*ký)$/i;
  for (const e of document.querySelectorAll('button, a, [role="button"]')) {
    const t = (e.innerText || '').trim();
    if (!t || t.length > 20 || !rx.test(t)) continue;
    const r = e.getBoundingClientRect();
    const st = getComputedStyle(e);
    if (r.width < 1 || r.height < 1 || r.top > 200) continue;
    if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') continue;
    return t;
  }
  return '';
}"""

# Tên cookie/localStorage của vmake trông giống dữ liệu đăng nhập. Chỉ dùng khi
# tab đã đóng (không còn trang để nhìn nút) — để không lưu đè phiên RỖNG.
_AUTH_KEY_RX = re.compile(r"token|auth|session|user|uid|account|login|ticket|passport|sid", re.I)


def _header_login_button(page):
    """Chữ của nút đăng nhập đang hiện ở thanh trên ('' nếu không thấy/không đọc được)."""
    try:
        return page.evaluate(_JS_HEADER_LOGIN_BUTTON) or ""
    except Exception:
        return ""


def _has_auth_data(state):
    """storage_state có cookie/localStorage của vmake trông như dữ liệu đăng nhập?"""
    for c in state.get("cookies", []):
        if "vmake" in c.get("domain", "") and _AUTH_KEY_RX.search(c.get("name", "")):
            return True
    for o in state.get("origins", []):
        if "vmake" in o.get("origin", ""):
            for it in o.get("localStorage", []):
                if _AUTH_KEY_RX.search(it.get("name", "")):
                    return True
    return False


def _write_session(state, session_path):
    """Ghi phiên kiểu 'ghi tạm rồi thay' -> không bao giờ để lại file hỏng nửa chừng."""
    os.makedirs(os.path.dirname(session_path), exist_ok=True)
    tmp = session_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, session_path)


def open_login(session_path, should_finish, log=print, reset_finish=None):
    """
    Mở trình duyệt cho người dùng TỰ đăng nhập vmake, rồi LƯU session ra
    `session_path` để các lần sau khỏi đăng nhập lại.

    should_finish(): hàm trả True khi người dùng bấm 'Tôi đã đăng nhập xong'.
    reset_finish(): xoá cờ đó để chờ người dùng bấm LẠI (khi chưa thấy đăng nhập).
    Trả về True nếu lưu được session.

    KHÔNG lưu phiên khi trang vẫn còn nút "Log in" (bấm 'xong' quá sớm / Google
    chặn đăng nhập) — trước đây lưu luôn phiên RỖNG mà app vẫn báo "Đã có phiên ✓",
    lần chạy sau vmake bắt đăng nhập lại. Bấm 'xong' lần 2 thì vẫn lưu (phòng khi
    vmake đổi giao diện làm kiểm tra nhầm).
    """
    _use_bundled_browsers()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise ImportError(
            "Chưa cài Playwright. Chạy: pip install playwright && playwright install chromium"
        ) from e

    with sync_playwright() as p:
        browser = _launch_browser(p, headless=False)
        context = _new_context(browser, session_path, headless=False)  # nạp session cũ nếu có
        page = context.new_page()
        try:
            page.goto(UPLOAD_URL, wait_until="domcontentloaded")
            log("Hãy ĐĂNG NHẬP trên cửa sổ trình duyệt vừa mở (nút tài khoản góc phải).")
            log("Xong rồi bấm nút 'Tôi đã đăng nhập xong' trong app để lưu phiên.")
            warned = False
            while True:
                # Chờ tới khi người dùng xác nhận đã đăng nhập (hoặc đóng tab).
                while not should_finish():
                    if page.is_closed():
                        break
                    page.wait_for_timeout(300)
                state = context.storage_state()
                if page.is_closed():
                    # Không còn trang để nhìn nút -> dựa vào cookie; không có thì
                    # GIỮ NGUYÊN phiên cũ thay vì ghi đè bằng phiên rỗng.
                    if not _has_auth_data(state):
                        log("Tab vmake đã đóng mà CHƯA thấy đăng nhập — KHÔNG lưu phiên "
                            "(giữ phiên cũ nếu có). Bấm 'Đăng nhập vmake & lưu phiên' để làm lại.")
                        return False
                    break
                btn = _header_login_button(page)
                if not btn or warned or reset_finish is None:
                    if btn:
                        log(f"Vẫn thấy nút “{btn}” nhưng anh/chị xác nhận lần 2 — vẫn lưu phiên.")
                    break
                warned = True
                log(f"CHƯA đăng nhập xong — trang vmake vẫn còn nút “{btn}”. Hãy đăng nhập "
                    "tới khi thấy ẢNH ĐẠI DIỆN ở góc phải rồi bấm lại 'Tôi đã đăng nhập xong'.")
                reset_finish()
            _write_session(state, session_path)
            log(f"Đã lưu phiên đăng nhập: {session_path}")
            return True
        finally:
            try:
                browser.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# BATCH: xử lý nhiều video SONG SONG trong cùng 1 phiên (login = không giới hạn).
# Mỗi video là một <div class="task-card--...">: trong card có TÊN file, nút xoá
# (close-btn) và nút "Download 5s preview video" (CHỈ hiện khi xử lý xong; lúc đang
# xử lý hiện "Processing… %").
# ---------------------------------------------------------------------------
# PHẢI dùng "task-card--" (2 gạch) để chỉ khớp CARD THẬT (vd "task-card--Y5yr0"),
# KHÔNG dính "task-card-layout--" (div layout bên trong card, không có nút xoá).
TASK_CARD_SELECTOR = 'div[class*="task-card--"]'

# Ô upload ĐƠN — ô DUY NHẤT dùng được ở luồng MIỄN PHÍ.
# Trang có 3 ô input[type=file]: 1 ô đơn (multiple=false) + 2 ô "Batch upload"
# (multiple=true, đang ẩn). TUYỆT ĐỐI không nạp file vào ô [multiple]: nó nhảy
# sang trang trả phí /batch-upload ("Plus 3 file, Pro 30 file") và XOÁ SẠCH task
# đang xử lý. Vì vậy luôn khoá selector bằng :not([multiple]) thay vì .first.
SINGLE_FILE_INPUT_SELECTOR = 'input[type="file"]:not([multiple])'

# vmake DỰNG LẠI ô input sau mỗi lần up thành công. Nếu lần nạp kế rơi trúng lúc
# đó, file bị NUỐT IM LẶNG: set_input_files vẫn "thành công", nhưng không có card
# nào sinh ra -> chính là lỗi "không thấy card '...' sau khi up". Cách trị: nạp
# xong XÁC NHẬN có card mới (card hiện sau ~0.5s), chưa có thì nạp lại ngay.
#
# CỬA SỔ CHỜ phải RỘNG TAY: card thường hiện ~0.4–0.7s, nhưng khi máy chậm / mạng
# lag / đang chạy nhiều video song song thì có thể vài giây. Nếu để cửa sổ quá hẹp
# (vd 2s) mà card render trễ, ta tưởng "bị nuốt" rồi NẠP LẠI -> sinh CARD TRÙNG:
# 2 card cùng 1 đoạn -> vượt batch_size -> vmake xử lý dồn -> đoạn kẹt "Processing"
# mãi tới timeout. Vì _wait_new_card poll 150ms và TRẢ VỀ NGAY khi thấy card, để
# cửa sổ rộng gần như miễn phí ở ca thường mà chặn được nạp-trùng.
UPLOAD_CONFIRM_S = 8.0   # cửa sổ chờ card mới (thường thấy trong <1s; rộng để tránh nạp trùng)
UPLOAD_TRIES = 4         # nuốt thật (rất hiếm) mới cần nạp lại

# Trần thời gian GIÃN CÁCH giữa các lần up (giây). Đủ để de-clump tránh dồn vmake
# mà không treo lâu, kể cả khi cấu hình để delay_max lớn.
STAGGER_CAP_S = 8.0


def _wait_new_card(page, before, timeout=UPLOAD_CONFIRM_S):
    """
    Chờ có CARD MỚI so với `before` (số card trước khi nạp). Trả về card mới —
    vmake CHÈN card mới lên ĐẦU danh sách — hoặc None nếu file bị nuốt.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        page.wait_for_timeout(150)
        cards = _leaf_cards(page)
        if len(cards) > before:
            return cards[0]
    return None


def _leaf_cards(page):
    """
    Danh sách CARD LÁ (mỗi video 1 cái) — phần tử task-card KHÔNG chứa task-card con.
    Lọc bỏ thẻ CHA/wrapper (bọc nhiều card) để không bấm/đối chiếu nhầm.
    """
    out = []
    try:
        loc = page.locator(TASK_CARD_SELECTOR)
        n = loc.count()
    except Exception:
        return out
    for i in range(n):
        c = loc.nth(i)
        try:
            if c.locator(TASK_CARD_SELECTOR).count() == 0:   # không có card con -> card lá
                out.append(c)
        except Exception:
            continue
    return out


def _leaf_card_by_name(page, name):
    """Card LÁ có tên file `name` trong text (hoặc None)."""
    for card in _leaf_cards(page):
        try:
            if name in (card.inner_text() or ""):
                return card
        except Exception:
            continue
    return None


def _wait_task_card(page, name, timeout=45):
    """
    Chờ CARD LÁ mang đúng TÊN xuất hiện (nhãn tên render trễ, có thể ~15–20s sau
    khi card hiện). Chỉ cần khi loại xoá ≠ Smart — lúc đó phải bấm đúng card để
    chọn loại + Apply. Việc CÓ lên hay không đã do _batch_upload xác nhận bằng
    card mới, nên ở đây không đoán mò theo số lượng nữa.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        c = _leaf_card_by_name(page, name)
        if c is not None:
            return c
        page.wait_for_timeout(300)
    return None


def _card_preview_button(card):
    """
    Nút tải FREE ('Download ... preview') bên TRONG card; None nếu chưa xong.

    TRƯỚC ĐÂY chỉ dò chữ 'preview' -> nếu vmake rút gọn nhãn còn 'Download' thì
    KHÔNG nhận ra card đã xong -> card bị coi là 'quá lâu', xoá & up lại vòng vòng
    (đúng lỗi 'xử lý xong không tải về'). NAY dò chữ 'download' (bao trùm cả nhãn
    cũ 'Download 5s preview video'), CHỈ BỎ nút trả phí (full/HD/pro…). Ưu tiên nút
    có 'preview'; nếu không có thì lấy nút 'download' free đầu tiên.
    """
    try:
        loc = card.get_by_text(re.compile(r"download", re.I))
        n = loc.count()
    except Exception:
        return None
    fallback = None
    for i in range(n):
        try:
            el = loc.nth(i)
            if not el.is_visible():
                continue
            txt = el.inner_text() or ""
        except Exception:
            continue
        if PAID_DOWNLOAD_RX.search(txt):     # bỏ nút trả phí (Download full / HD…)
            continue
        if re.search(r"preview", txt, re.I):  # đúng nút preview free
            return el
        if fallback is None:                  # dự phòng: nút 'download' free đầu tiên
            fallback = el
    return fallback


_CONFIRM_TEXTS = ["Delete", "Confirm", "Yes", "OK", "Remove",
                  "Xoá", "Xóa", "Đồng ý", "确认", "确定", "删除", "是"]


def _delete_card(page, card, log, name=None):
    """
    Xoá 1 card — RÊ CHUỘT vào card (nút × thường chỉ bấm được khi hover), thử nhiều
    cách bấm + xác nhận hộp thoại, KIỂM CHỨNG đã biến mất (theo tên hoặc đếm card).
    """
    try:
        before = len(_leaf_cards(page))
    except Exception:
        before = None
    # Rê chuột vào card để hiện/kích hoạt nút ×.
    try:
        card.scroll_into_view_if_needed(timeout=1500)
        card.hover(timeout=1500)
        page.wait_for_timeout(250)
    except Exception:
        pass
    # Nút xoá có thể đổi class theo bản vmake -> thử NHIỀU selector (đừng bám 1 tên).
    cb = None
    for sel in (
        'div[class*="close-btn"]', '[class*="vmake-delete-icon"]',
        '[class*="delete"]', '[class*="remove"]', '[class*="trash"]',
        'div[class*="close"]', 'span[class*="close"]',
        '[aria-label*="delete" i]', '[aria-label*="remove" i]',
        '[aria-label*="close" i]', 'button[class*="close"]',
    ):
        try:
            loc = card.locator(sel).first
            if loc.count() > 0:
                cb = loc
                break
        except Exception:
            continue
    if cb is None:
        return False

    for how in ("click", "force", "js"):
        try:
            try:
                cb.hover(timeout=800)
            except Exception:
                pass
            if how == "click":
                cb.click(timeout=1500)
            elif how == "force":
                cb.click(force=True, timeout=1500)
            else:
                cb.dispatch_event("click")
        except Exception:
            continue
        # vmake xoá NGAY (không hộp xác nhận) -> chờ chút rồi kiểm chứng đã mất.
        page.wait_for_timeout(500)
        if name is not None:
            if _leaf_card_by_name(page, name) is None:
                return True
        elif before is not None:
            if len(_leaf_cards(page)) < before:
                return True
    return False


def _clear_all_task_cards(page, log, max_clear=80):
    """Xoá SẠCH mọi CARD LÁ cũ còn sót TRƯỚC khi bắt đầu. Trả về số card còn lại."""
    cleared = 0
    stuck = 0
    for _ in range(max_clear):
        leaves = _leaf_cards(page)
        before = len(leaves)
        if before == 0:
            break
        _delete_card(page, leaves[0], log)
        page.wait_for_timeout(300)
        if len(_leaf_cards(page)) >= before:   # không giảm -> kẹt
            stuck += 1
            if stuck >= 2:                      # bỏ cuộc SỚM (khỏi treo cả phút)
                break
        else:
            stuck = 0
            cleared += 1
    left = len(_leaf_cards(page))
    if cleared:
        log(f"  Đã xoá sạch {cleared} task cũ.")
    log(f"  Số task còn lại trước khi up: {left}")
    if left > 0:
        log("  (Chưa xoá hết task cũ — CỨ CHẠY TIẾP: tải về đối chiếu theo TÊN file "
            "nên task cũ tên khác sẽ không bị tải nhầm.)")
    return left


def _is_visible(loc):
    try:
        return loc.is_visible()
    except Exception:
        return False


def _find_apply_button(page, card):
    """
    Tìm nút 'Apply' của card vừa chọn loại. Ưu tiên TRONG card; nếu không có (vmake
    đôi khi render Apply ở lớp ngoài card), thử TOÀN TRANG nhưng CHỈ khi đang hiện
    ĐÚNG 1 nút Apply (tránh bấm nhầm Apply của card khác lúc chạy song song).
    """
    for scope, page_level in ((card, False), (page, True)):
        try:
            ap = scope.get_by_role("button", name=re.compile(r"\bApply\b", re.I))
            if ap.count() == 0:
                ap = scope.get_by_text(re.compile(r"^\s*Apply\s*$", re.I))
            vis = [ap.nth(i) for i in range(ap.count()) if _is_visible(ap.nth(i))]
        except Exception:
            continue
        if not page_level and vis:
            return vis[0]          # trong card: lấy cái đầu
        if page_level and len(vis) == 1:
            return vis[0]          # toàn trang: chỉ khi duy nhất
    return None


def _card_has_apply(card):
    """Card còn nút Apply đang hiện = CHƯA bắt đầu xử lý."""
    try:
        ap = card.get_by_role("button", name=re.compile(r"\bApply\b", re.I))
        if ap.count() == 0:
            ap = card.get_by_text(re.compile(r"^\s*Apply\s*$", re.I))
        return any(_is_visible(ap.nth(i)) for i in range(ap.count()))
    except Exception:
        return False


def _card_is_processing(card):
    try:
        t = card.inner_text() or ""
    except Exception:
        return False
    return bool(re.search(r"process|\d{1,3}\s*%", t, re.I)) and not _card_has_apply(card)


def _confirm_started(page, card, btn, log, max_clicks=3):
    """
    Sau khi bấm Apply: chờ card CHẠY THẬT (nút Apply biến mất). vmake (12/2026) bật
    popup mời mua gói lúc bấm Apply -> đóng popup rồi bấm Apply LẠI (giống người
    dùng làm tay: tắt popup 1 lần là chạy). Trả về:
      "applied" — card đã chạy;  "blocked" — bấm mấy lần popup vẫn bật, card không
      chạy (vmake giới hạn số video song song / hết lượt);  "unknown" — không rõ.
    """
    clicks, popups = 1, 0
    for _ in range(24):                     # ~12s
        page.wait_for_timeout(500)
        if _close_blocking_modals(page, log):
            popups += 1
            page.wait_for_timeout(500)
        if not _card_has_apply(card):
            return "applied"
        if popups and clicks < max_clicks:
            try:
                b = _find_apply_button(page, card) or btn
                _click_through(page, b, log)
                clicks += 1
                log(f"  Đã tắt popup — bấm lại Apply (lần {clicks}).")
            except Exception:
                pass
    if popups >= 2 or (popups and clicks >= max_clicks):
        return "blocked"
    return "unknown"


def _apply_type_in_card(page, card, removal_type, log):
    """
    Chọn thẻ loại TRONG card rồi bấm 'Apply' để BẮT ĐẦU xử lý. Trả về:
      "applied" / "started" (card tự chạy, không cần Apply) — OK;
      "blocked" — vmake bật popup mời mua gói mỗi lần Apply, card không chạy;
      False — không bấm được Apply.

    Từ 12/2026 loại Smart cũng PHẢI bấm Apply (trước đây vmake tự chạy ngay khi up).
    Khớp NGUYÊN tên loại (anchored) để 'Smart' không dính 'Smart pro' (trả phí).

    Nút 'Apply' render SAU khi chọn loại và đôi khi TRỄ (nhất là lúc chạy nhiều
    card song song, ~4.8s như cũ là không đủ -> card nằm im tới timeout). Vì vậy
    chờ RỘNG TAY (~24s) và CHỌN LẠI loại 1 lần ở giữa (phòng cú click loại đầu
    không ăn nên Apply không hiện).
    """
    is_smart = str(removal_type).strip().lower() == "smart"

    def _select_type():
        pat = re.compile(rf"^\s*{re.escape(removal_type)}\s*$", re.I)
        try:
            t = card.get_by_text(pat).first
            t.wait_for(state="visible", timeout=8000)
            _click_through(page, t, log)
            log(f"  Chọn loại '{removal_type}' trong card.")
            return True
        except Exception:
            log(f"  (Không thấy thẻ '{removal_type}' trong card — bỏ qua)")
            return False

    _close_blocking_modals(page, log)
    _select_type()
    page.wait_for_timeout(500)
    reselected = False
    for i in range(30):                     # 30 * 0.8s ≈ 24s
        _close_blocking_modals(page, log)
        btn = _find_apply_button(page, card)
        if btn is not None:
            try:
                _click_through(page, btn, log)
                log("  Đã bấm Apply.")
            except Exception:
                btn = None
            if btn is not None:
                st = _confirm_started(page, card, btn, log)
                return "applied" if st == "unknown" else st
        if is_smart and _card_is_processing(card):
            return "started"                # vmake kiểu cũ: Smart tự chạy, không có Apply
        if i == 12 and not reselected:      # ~10s vẫn chưa thấy -> chọn lại loại
            reselected = True
            _select_type()
        page.wait_for_timeout(800)
    log("  (Không thấy nút Apply trong card)")
    return False


def _wait_single_input(page, timeout=8):
    """
    Chờ ô upload ĐƠN (input[type=file]:not([multiple])) hiện lại rồi trả về
    locator.first — vmake DỰNG LẠI input sau mỗi lần up nên đôi khi phải chờ vài
    trăm ms. Trả về None nếu quá hạn (thực sự không có ô).
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            loc = page.locator(SINGLE_FILE_INPUT_SELECTOR)
            if loc.count() > 0:
                return loc.first
        except Exception:
            pass
        page.wait_for_timeout(200)
    return None


def _batch_upload(page, src, log):
    """
    Up 1 đoạn vào phiên bằng cách nạp THẲNG vào ô upload đơn (set_input_files) —
    KHÔNG bấm nút '+ Upload' rồi bắt hộp chọn file như trước: đường đó chậm (mỗi
    cú trượt tốn 8s chờ chooser) và hay trượt, khi trượt lại rơi xuống nhánh dự
    phòng nạp file vào ô đã chết -> đoạn không bao giờ lên -> "không thấy card".

    Nạp xong PHẢI thấy card mới thì mới tính là lên; bị nuốt thì nạp lại ngay.
    Trả về card vừa tạo. Ném lỗi nếu nuốt hết `UPLOAD_TRIES` lần.
    """
    name = os.path.basename(src)
    for attempt in range(1, UPLOAD_TRIES + 1):
        inp = _wait_single_input(page, timeout=8)
        if inp is None:
            # Ô upload biến mất. TUYỆT ĐỐI KHÔNG reload trang khi CÒN card đang xử
            # lý: page.goto() nạp lại trang -> XOÁ SẠCH mọi card in-flight (mất các
            # video đang chạy song song). Còn card -> chỉ chờ ô hiện lại. Chỉ khi
            # KHÔNG còn card nào (an toàn) mới mở lại trang upload.
            if _leaf_cards(page):
                inp = _wait_single_input(page, timeout=20)
            if inp is None and not _leaf_cards(page):
                log("  Không thấy ô upload — mở lại trang upload.")
                page.goto(UPLOAD_URL, wait_until="domcontentloaded")
                _wait_dom_ready(page)
                _dismiss_overlays(page, log)
                inp = _wait_single_input(page, timeout=8)
            if inp is None:
                log(f"  (chưa thấy ô upload cho '{name}' lần {attempt}/{UPLOAD_TRIES})")
                page.wait_for_timeout(500)
                continue

        before = len(_leaf_cards(page))
        try:
            inp.set_input_files(src, timeout=8000)
        except Exception as e:
            log(f"  (nạp '{name}' lỗi lần {attempt}/{UPLOAD_TRIES}: {str(e)[:70]})")
            page.wait_for_timeout(500)
            continue

        card = _wait_new_card(page, before)
        if card is not None:
            return card
        if attempt < UPLOAD_TRIES:
            log(f"  (vmake nuốt '{name}' lần {attempt} — nạp lại)")
    raise RuntimeError(f"vmake nuốt file, không tạo card sau {UPLOAD_TRIES} lần nạp")


# CHỈ dò trong LỚP PHỦ (popup/modal). TRƯỚC ĐÂY dò cả '[class*="upgrade"]',
# '[class*="login"]'… -> khớp luôn nút "Upgrade"/"Log in" trên THANH MENU vmake (lúc
# nào cũng hiện) -> báo nhầm "vmake CHẶN… popup: “Upgrade”" và DỪNG CẢ MẺ dù không
# hề có popup nào.
_WALL_SELECTORS = (
    '[role="dialog"]', '[aria-modal="true"]', '[class*="modal" i]',
    '[class*="dialog" i]', '[class*="popup" i]', '[class*="paywall" i]',
)
# Popup chặn thật luôn có câu giải thích; nhãn nút trơn ("Upgrade", "Log in") thì không.
_WALL_MIN_TEXT = 20


def _login_wall_text(page):
    """
    Sau khi bấm Download mà KHÔNG ra file: dò xem có popup ĐĂNG NHẬP / TRẢ PHÍ đang
    chặn không. Trả về đoạn text của popup (để báo cho người dùng) hoặc None.
    """
    for sel in _WALL_SELECTORS:
        try:
            loc = page.locator(sel)
            for i in range(min(loc.count(), 6)):
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    if el.evaluate("e => !!e.closest('header, nav')"):
                        continue        # thanh menu, không phải popup
                    t = " ".join((el.inner_text() or "").split())
                    if len(t) >= _WALL_MIN_TEXT and LOGIN_WALL_RX.search(t):
                        return t[:140]
                except Exception:
                    continue
        except Exception:
            continue
    return None


DEBUG_DIR = os.path.join(os.path.expanduser("~"), ".tnt_video_tool", "debug")
_DEBUG_MAX = 5          # mỗi lần chạy chụp tối đa 5 lần, khỏi đầy ổ
_debug_count = 0


def _save_debug(page, name, log):
    """
    Tải hụt mà KHÔNG có popup chặn -> chụp màn hình + HTML trang vào DEBUG_DIR để
    biết vmake đang hiện gì (đổi giao diện? nút mở menu?) mà sửa cho đúng.
    """
    global _debug_count
    if _debug_count >= _DEBUG_MAX:
        return
    _debug_count += 1
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        stem = os.path.join(DEBUG_DIR, time.strftime("%Y%m%d_%H%M%S_")
                            + os.path.splitext(name)[0][-40:])
        page.screenshot(path=stem + ".png", full_page=True)
        with open(stem + ".html", "w", encoding="utf-8") as f:
            f.write(page.content())
        log(f"  (Đã lưu ảnh chụp trang để soi lỗi: {stem}.png)")
    except Exception:
        pass


def _dismiss_login_wall(page, log):
    """Đóng popup đăng nhập/nâng cấp (Esc + bấm nút đóng) để không chắn các card sau."""
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
    except Exception:
        pass
    for sel in ('[class*="close"]', '[aria-label*="close" i]', 'button:has-text("×")'):
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=1500)
                page.wait_for_timeout(200)
                break
        except Exception:
            continue


def _try_download(page, btn, log, timeout_ms):
    """Bấm nút tải, chờ file. Trả về (download, None) hoặc (None, lỗi)."""
    try:
        with page.expect_download(timeout=timeout_ms) as dl:
            _click_through(page, btn, log)
        return dl.value, None
    except Exception as e:
        return None, e


def _download_card(page, card, dst, log, timeout_ms=45000):
    """
    Tải bản preview của ĐÚNG card này về dst. Trả về tên file gốc vmake gợi ý.

    Nếu bấm Download mà không ra file (hết giờ chờ): kiểm tra có popup ĐĂNG NHẬP /
    TRẢ PHÍ chặn tải free ẩn danh không. Có -> ném LoginRequired (dừng mẻ, báo rõ
    'cần đăng nhập') thay vì lặp vô hạn tốn hàng chục giây mỗi vòng.
    """
    btn = _card_preview_button(card)
    if btn is None:
        raise RuntimeError("card chưa có nút Download preview")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    _close_blocking_modals(page, log)
    download, err = _try_download(page, btn, log, timeout_ms)
    if download is None and _close_blocking_modals(page, log):
        # Popup mời mua gói bật lên ĐÚNG lúc bấm -> đã đóng, thử tải lại 1 lần.
        # KHÔNG coi ngay là "vmake chặn, cần đăng nhập" (popup có chữ Subscribe/Upgrade).
        download, err = _try_download(page, btn, log, timeout_ms)
    if download is None:
        wall = _login_wall_text(page)
        if wall:
            _dismiss_login_wall(page, log)
            raise LoginRequired(
                "vmake CHẶN tải bản preview free — hiện popup: "
                f"“{wall}”.\nHãy ĐĂNG NHẬP vmake (mục 'Phiên đăng nhập vmake' trong "
                "tool) rồi chạy lại; các đoạn đã tải xong sẽ được giữ, chỉ chạy tiếp "
                "đoạn còn thiếu."
            )
        _save_debug(page, os.path.basename(dst), log)
        raise err
    download.save_as(dst)
    try:
        return download.suggested_filename or ""
    except Exception:
        return ""


def _seg_index_token(name):
    """Chỉ số đuôi của tên đoạn ('MyVid_003.mp4' -> '003'); None nếu không có."""
    m = re.search(r"_(\d{2,})\.[A-Za-z0-9]+$", name)
    return m.group(1) if m else None


def _card_match_name(card, names, log=None):
    """
    Đọc TEXT trong 1 card, trả về tên đoạn (đang chờ) khớp DUY NHẤT trong card đó.

    1) Khớp CHÍNH XÁC tên file (chắc nhất). Khớp >1 -> None + cảnh báo (tránh tải nhầm).
    2) Khớp NỚI: vmake có thể RÚT GỌN tên dài (vd 'Ten_video_dai...003.mp4') khiến
       khớp chính xác trượt -> card xong nhưng không nhận ra -> kẹt vòng lặp. Khi đó
       đối chiếu 'vài ký tự đầu tên' + 'chỉ số đuôi đoạn' (đủ phân biệt các đoạn cùng
       video), CHỈ nhận khi khớp NỚI ra DUY NHẤT 1 tên.
    """
    try:
        txt = card.inner_text() or ""
    except Exception:
        return None
    hits = [nm for nm in names if nm in txt]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        if log:
            log(f"  (CẢNH BÁO: 1 card chứa nhiều tên {hits} — bỏ qua, tránh tải nhầm)")
        return None

    # --- khớp NỚI cho tên bị rút gọn ---
    low = txt.lower()
    loose = []
    for nm in names:
        idx = _seg_index_token(nm)
        if not idx:
            continue
        head = os.path.splitext(nm)[0].lower()[:5]   # vài ký tự đầu (trước phần bị cắt)
        if head and head in low and idx in low:
            loose.append(nm)
    if len(loose) == 1:
        if log:
            log(f"  (khớp NỚI theo tên rút gọn -> '{loose[0]}')")
        return loose[0]
    return None


def _handle_one_done_card(page, in_flight, log):
    """
    Tìm MỘT card ĐÃ XONG (có nút Download), đọc TÊN ngay trong card đó, tải về ĐÚNG
    dst của tên đó rồi xoá card. Xử lý từng card một để khỏi lệch chỉ số khi xoá.
    Trả về tên đã xử lý, hoặc None nếu chưa có card nào xong.
    """
    names = list(in_flight.keys())
    # Gom các card ĐÃ XONG (có nút Download).
    done_cards = []
    for card in _leaf_cards(page):
        try:
            if _card_preview_button(card) is not None:
                done_cards.append(card)
        except Exception:
            continue
    if not done_cards:
        return None

    # Ghép card-xong với tên đoạn: ưu tiên khớp theo TÊN (chính xác/nới).
    target = None          # (card, name) sẽ tải ở lượt này
    unmatched = []
    for card in done_cards:
        nm = _card_match_name(card, names, log)
        if nm is not None:
            target = (card, nm)
            break
        unmatched.append(card)

    # SUY LUẬN (match-by-elimination): không khớp được tên NHƯNG chỉ còn ĐÚNG 1 đoạn
    # in-flight và ĐÚNG 1 card xong -> chắc chắn là nó. Cứu đúng ca 'đoạn cuối kẹt vì
    # tên hiển thị lạ' thay vì để nó timeout & up lại vòng vòng. Chỉ làm khi 1-1 để
    # KHÔNG bao giờ tải nhầm khi nhiều đoạn chạy song song.
    if target is None and len(names) == 1 and len(unmatched) == 1:
        target = (unmatched[0], names[0])
        log(f"  (suy luận: card xong duy nhất -> đoạn còn lại '{names[0]}')")

    if target is None:
        return None

    card, matched = target
    info = in_flight[matched]
    # Card này vừa tải hụt (bấm Download không ra file, không có popup) -> NGHỈ ngắn
    # trước khi thử lại, khỏi bấm 'dead-download' liên tục (mỗi lần chờ vài chục giây).
    if info.get("dl_cooldown", 0) > time.time():
        return None
    try:
        sug = _download_card(page, card, info["dst"], log)
    except LoginRequired:
        raise   # dừng cả mẻ, báo rõ 'cần đăng nhập' (không lặp vô hạn)
    except Exception as e:
        info["dl_cooldown"] = time.time() + 20   # nghỉ 20s rồi mới thử tải lại card này
        log(f"  Lỗi tải card '{matched}': {e}")
        return None
    # --- tải THÀNH CÔNG: nghiệm thu file rồi xoá card + gỡ khỏi in_flight ---
    if os.path.exists(info["dst"]) and _valid_video(info["dst"]):
        _delete_card(page, card, log, name=matched)   # xoá + kiểm chứng đã mất
        del in_flight[matched]
        log(f"  [✓] '{matched}' -> {os.path.basename(info['dst'])} (vmake gửi: {sug})")
        return matched
    # tải hỏng -> xoá file để poll sau thử lại
    try:
        if os.path.exists(info["dst"]):
            os.remove(info["dst"])
    except OSError:
        pass
    return None


PROGRESS_CAP = 4   # đoạn còn tiến triển được chờ tối đa 4 lần timeout kể từ lúc up
_PROGRESS_RX = re.compile(r"process\w*\W{0,5}(\d{1,3})\s*%", re.I)
_PCT_RX = re.compile(r"(\d{1,3})\s*%")


def _card_progress(page, name):
    """% xử lý vmake đang hiện trên card của đoạn `name` (vd 'Processing... 71%'),
    None nếu không đọc được."""
    card = _leaf_card_by_name(page, name)
    if card is None:
        return None
    try:
        txt = card.inner_text() or ""
    except Exception:
        return None
    m = _PROGRESS_RX.search(txt) or _PCT_RX.search(txt)
    if not m:
        return None
    v = int(m.group(1))
    return v if 0 < v <= 100 else None


def _run_batch(page, pending, removal_type, batch_size,
               per_video_timeout, delay_min, delay_max, log, should_stop):
    """
    Pipeline batch: giữ tối đa `batch_size` video xử lý song song. Cái nào XONG
    (card hiện nút Download preview) thì tải ĐÚNG theo tên -> xoá card -> up cái kế.
    Vì đối chiếu theo TÊN nên ghép nối không sai thứ tự. Trả về số đoạn xong.
    """
    import random
    MAX_ATTEMPTS = 3
    cap = batch_size   # số video chạy song song; tự GIẢM nếu vmake chặn (popup khi Apply)
    attempts = {}
    in_flight = {}   # name -> {"src","dst","t0"}
    failed = []      # đoạn lỗi quá số lần -> BỎ QUA (không dừng cả mẻ)
    done = 0
    uploaded_any = False   # đã up ít nhất 1 đoạn -> mới cần giãn cách giữa các lần

    while (pending or in_flight) and not should_stop():
        _close_blocking_modals(page, log)   # popup quảng cáo bật giữa chừng che cả trang
        # 1) Up bù cho đủ batch_size.
        while len(in_flight) < cap and pending and not should_stop():
            src, dst = pending.pop(0)
            name = os.path.basename(src)
            try:
                # GIÃN CÁCH giữa các lần up: nếu nạp dồn dập, vmake nhận nhiều video
                # cùng lúc -> xử lý phía client bị dồn -> đoạn kẹt "Processing" tới
                # timeout. Nghỉ ngẫu nhiên delay_min..delay_max trước mỗi lần up kế
                # (không nghỉ trước đoạn đầu tiên). CHẶN TRẦN STAGGER_CAP_S để dù cấu
                # hình cũ để delay lớn (mặc định cũ tới 50s) cũng KHÔNG treo cả chục
                # phút chỉ để giãn cách. Ngắt được nếu người dùng dừng.
                if uploaded_any:
                    gap = min(random.uniform(delay_min, delay_max), STAGGER_CAP_S)
                    _interruptible_sleep(gap, should_stop)
                    if should_stop():
                        break
                # Nạp file + XÁC NHẬN có card mới -> đoạn CHẮC CHẮN đã lên.
                _batch_upload(page, src, log)
                uploaded_any = True
                # TRACK NGAY sau khi card đã lên (TRƯỚC bước chọn loại): mọi trục
                # trặc chọn-loại về sau KHÔNG khiến up trùng đoạn này -> không sinh
                # card thừa gây quá tải. Nếu card không chạy được sẽ được nhánh
                # "quá lâu" xoá + xử lý lại SẠCH (không chồng card).
                in_flight[name] = {"src": src, "dst": dst, "t0": time.time()}
                log(f"  [+] Up '{name}' — đang xử lý {len(in_flight)}/{cap}")
                if True:   # MỌI loại (kể cả Smart, từ 12/2026) đều phải chọn loại + Apply
                    # PHẢI chờ card render XONG control rồi mới chọn loại
                    # + Apply. Dấu hiệu card đã render xong = nhãn TÊN hiện (cùng lúc
                    # với thẻ loại + nút Apply). BỎ bước chờ này (tối ưu tốc độ trước
                    # đây) khiến apply chạy khi card CHƯA có thẻ Subtitle/Apply ->
                    # "Không thấy thẻ Subtitle" -> hỏng cả mẻ. Giữ lại _wait_task_card.
                    card = _wait_task_card(page, name, timeout=90)
                    if card is not None:
                        st = _apply_type_in_card(page, card, removal_type, log)
                        if st == "blocked":
                            # vmake bật popup mời mua gói mỗi lần Apply -> thường do
                            # chạy SONG SONG quá số video tài khoản free cho phép.
                            c = _leaf_card_by_name(page, name) or card
                            try:
                                _delete_card(page, c, log, name=name)
                            except Exception:
                                pass
                            del in_flight[name]
                            pending.insert(0, (src, dst))   # không tính là 1 lần lỗi
                            if not in_flight:
                                raise VmakeBlocked(
                                    "vmake cứ hiện popup mời mua gói mỗi lần bấm Apply, kể cả "
                                    "khi chỉ chạy 1 video — có thể tài khoản đã HẾT LƯỢT FREE "
                                    "hôm nay. Thử lại sau, hoặc đăng nhập tài khoản khác. Các "
                                    "đoạn đã tải xong được giữ, lần sau chỉ chạy tiếp đoạn thiếu."
                                )
                            cap = len(in_flight)
                            log(f"  vmake chặn chạy thêm video song song (popup mua gói khi Apply) "
                                f"— giảm còn {cap} video cùng lúc, '{name}' chờ chạy sau.")
                            break
                        if not st:
                            # KHÔNG bấm được Apply -> card sẽ NẰM IM tới hết timeout
                            # (lãng phí vài phút). Card chưa chạy nên XOÁ + xử lý lại
                            # NGAY cho nhanh, thay vì chờ nhánh "quá lâu".
                            c = _leaf_card_by_name(page, name) or card
                            try:
                                _delete_card(page, c, log, name=name)
                            except Exception:
                                pass
                            del in_flight[name]
                            attempts[name] = attempts.get(name, 0) + 1
                            if attempts[name] >= MAX_ATTEMPTS:
                                failed.append(name)
                                log(f"  [BỎ QUA] '{name}' không Apply được {MAX_ATTEMPTS} lần — chạy tiếp đoạn khác.")
                            else:
                                log(f"  '{name}' chưa Apply được — xoá & xử lý lại ngay (đỡ chờ timeout).")
                                pending.append((src, dst))
                            break
                    else:
                        log(f"  (chưa thấy nhãn '{name}' để chọn loại — chờ xử lý, làm lại nếu quá lâu)")
            except LoginRequired:
                raise
            except Exception as e:
                if name in in_flight:
                    # Card ĐÃ lên & đang track; lỗi chỉ ở bước chọn loại/Apply. TUYỆT
                    # ĐỐI KHÔNG up lại (sẽ sinh card trùng) — giữ nguyên, để nhánh
                    # "quá lâu" dọn + làm lại sạch nếu card không xử lý được.
                    log(f"  (lỗi sau khi '{name}' đã lên: {str(e)[:80]} — giữ card, xử lý tiếp)")
                    break
                attempts[name] = attempts.get(name, 0) + 1
                log(f"  Lỗi up '{name}' (lần {attempts[name]}/{MAX_ATTEMPTS}): {e}")
                if attempts[name] >= MAX_ATTEMPTS:
                    # BỎ QUA đoạn này (không dừng cả mẻ) — khi ghép sẽ dùng đoạn gốc.
                    failed.append(name)
                    log(f"  [BỎ QUA] '{name}' lỗi {MAX_ATTEMPTS} lần khi up — chạy tiếp đoạn khác.")
                else:
                    pending.append((src, dst))
                break

        if should_stop():
            break

        # 2) Tải MỘT card đã xong (nếu có) rồi QUAY LẠI up bù NGAY video kế tiếp
        #    (pipeline: cái nào xong là đẩy cái mới lên, không chờ cả batch xong).
        handled = _handle_one_done_card(page, in_flight, log)
        if handled is not None:
            done += 1
            continue

        # 3) Không card nào xong -> đoạn quá lâu thì xoá + đẩy về CUỐI hàng đợi (xử
        #    lý sau cùng), rồi nghỉ ngắn trước khi poll tiếp.
        now = time.time()
        for name, info in list(in_flight.items()):
            if now - info.get("t_prog", info["t0"]) <= per_video_timeout:
                continue
            # vmake (xử lý phía máy chủ) có lúc rất CHẬM nhưng VẪN CHẠY: % trên card
            # còn tăng so với lần xét trước -> chờ thêm 1 lượt timeout thay vì xoá &
            # up lại (up lại = xếp hàng lại từ đầu, càng lâu). Chặn trần
            # PROGRESS_CAP lần timeout để card treo thật không giữ chỗ mãi.
            pct = _card_progress(page, name)
            if (pct and pct != info.get("pct")
                    and now - info["t0"] < PROGRESS_CAP * per_video_timeout):
                info["pct"], info["t_prog"] = pct, now
                log(f"  '{name}' vmake chậm nhưng vẫn chạy ({pct}%) — chờ thêm.")
                continue
            attempts[name] = attempts.get(name, 0) + 1
            log(f"  '{name}' quá lâu (>{int(per_video_timeout)}s) "
                f"(lần {attempts[name]}/{MAX_ATTEMPTS}) — xử lý lại.")
            c = _leaf_card_by_name(page, name)
            if c is not None:
                _delete_card(page, c, log, name=name)
            del in_flight[name]
            if attempts[name] >= MAX_ATTEMPTS:
                # BỎ QUA đoạn này (không dừng cả mẻ) — khi ghép sẽ dùng đoạn gốc.
                failed.append(name)
                log(f"  [BỎ QUA] '{name}' timeout {MAX_ATTEMPTS} lần — chạy tiếp đoạn khác.")
            else:
                pending.append((info["src"], info["dst"]))

        if in_flight or pending:
            _interruptible_sleep(2.0, should_stop)

    if failed:
        log(f"  Xong mẻ. {len(failed)} đoạn KHÔNG xử lý được (ghép sẽ dùng đoạn gốc): "
            + ", ".join(failed))
    return done


def process_videos(jobs, mode="auto", headless=False, per_video_timeout=300,
                   delay_min=1.0, delay_max=50.0, removal_type="Smart",
                   session_path=None, batch_size=10,
                   log=print, should_stop=lambda: False, **_legacy):
    """
    Xử lý các đoạn qua vmake bằng CHẾ ĐỘ BATCH: giữ `batch_size` video chạy song
    song trong cùng 1 phiên đăng nhập (login = không giới hạn). Tải về ĐÚNG theo
    TÊN file nên ghép nối không sai thứ tự. Resume: đoạn đã có file thì bỏ qua.
    """
    _use_bundled_browsers()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise ImportError(
            "Chưa cài Playwright. Chạy: pip install playwright && playwright install chromium"
        ) from e

    if delay_max < delay_min:
        delay_min, delay_max = delay_max, delay_min
    batch_size = max(1, int(batch_size or 5))

    jobs_list = list(jobs)
    pending, done = [], 0
    for src, dst in jobs_list:
        if os.path.exists(dst):
            done += 1
        else:
            pending.append((src, dst))
    if not pending:
        log("Tất cả đoạn đã có sẵn — không cần xử lý.")
        return done

    if session_path and os.path.exists(session_path):
        log(f"Dùng phiên đăng nhập: {session_path}")
    else:
        log("CHƯA đăng nhập — chạy ẩn danh (dễ bị giới hạn). Nên đăng nhập để xử lý không giới hạn.")
    log(f"Batch {batch_size} video song song. Cần xử lý {len(pending)} đoạn.")

    with sync_playwright() as p:
        browser = _launch_browser(p, headless)
        context = _new_context(browser, session_path, headless)
        page = context.new_page()
        _harden_page(context, page, log)   # chống throttle TRƯỚC khi điều hướng
        try:
            page.goto(UPLOAD_URL, wait_until="domcontentloaded")
            _wait_dom_ready(page)
            _dismiss_overlays(page, log)
            page.wait_for_timeout(1500)
            if session_path and os.path.exists(session_path):
                btn = _header_login_button(page)
                if btn:
                    log(f"CẢNH BÁO: đã nạp phiên nhưng vmake vẫn hiện nút “{btn}” — phiên "
                        "có thể đã hết hạn/chưa đăng nhập. Nếu bị chặn, bấm 'Đăng nhập "
                        "vmake & lưu phiên' để đăng nhập lại.")
            # Phiên đăng nhập khôi phục task cũ khá TRỄ (có cái hiện sau cả chục
            # giây) -> dọn 1 lần là chưa chắc sạch: card cũ lò dò hiện sau đó sẽ
            # bị đếm nhầm thành "card mới" lúc xác nhận upload. Dọn tới khi ĐỨNG YÊN,
            # NHƯNG nếu nút xoá của vmake đổi (xoá không được) thì KHÔNG cố mãi (treo
            # cả phút) — dọn tối đa 2 lượt rồi CHẠY TIẾP (tải về đối chiếu theo TÊN).
            for _ in range(2):
                _close_blocking_modals(page, log)
                _clear_all_task_cards(page, log)
                page.wait_for_timeout(1500)
                if not _leaf_cards(page):
                    break

            done += _run_batch(page, pending, removal_type, batch_size,
                               per_video_timeout, delay_min, delay_max,
                               log, should_stop)
        finally:
            try:
                browser.close()
            except Exception:
                pass
    return done
