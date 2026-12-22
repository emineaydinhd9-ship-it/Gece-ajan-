import datetime
import html
import json
import os
import re
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html.parser import HTMLParser

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
TR_TZ = datetime.timezone(datetime.timedelta(hours=3))


def log(msg: str) -> None:
    print(msg, flush=True)


def http_get_bytes(url: str, timeout: int = 30, retries: int = 2) -> bytes:
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": USER_AGENT},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2)
    raise last_err


def decode_bytes(raw: bytes, prefer_win1254: bool = False) -> str:
    encodings = ("windows-1254", "utf-8") if prefer_win1254 else ("utf-8", "windows-1254")
    for enc in encodings:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def strip_html(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style", "noscript", "head"):
            self._skip = True

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "head"):
            self._skip = False

    def handle_data(self, data: str) -> None:
        if not self._skip:
            text = data.strip()
            if text:
                self._parts.append(text)

    def get_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self._parts)).strip()


class ResmiGazeteParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_item = False
        self._div_depth = 0
        self._in_a = False
        self._current_href = ""
        self._current_text: list[str] = []
        self.items: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        attrs_dict = dict(attrs)
        if tag == "div":
            cls = attrs_dict.get("class", "")
            if not self._in_item and "fihrist-item" in cls.split():
                self._in_item = True
                self._div_depth = 1
            elif self._in_item:
                self._div_depth += 1
        elif tag == "a" and self._in_item:
            self._in_a = True
            self._current_href = attrs_dict.get("href", "").strip()
            self._current_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_a:
            title = re.sub(r"\s+", " ", "".join(self._current_text)).strip()
            title = re.sub(r"^[–\-—\s]+", "", title).strip()
            if self._current_href and title:
                self.items.append((title, self._current_href))
            self._in_a = False
            self._current_href = ""
            self._current_text = []
        elif tag == "div" and self._in_item:
            self._div_depth -= 1
            if self._div_depth <= 0:
                self._in_item = False

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._current_text.append(data)


def read_lines(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def fetch_resmi_gazete(today_str: str) -> list[dict]:
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={today_str}"
    raw = http_get_bytes(url, timeout=30, retries=2)
    content = decode_bytes(raw, prefer_win1254=True)
    parser = ResmiGazeteParser()
    parser.feed(content)
    items = []
    for title, href in parser.items:
        full_url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", href)
        items.append({
            "title": title,
            "link": full_url,
            "date": today_str,
            "source": "Resmî Gazete",
            "description": "",
        })
    return items


def local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1].lower()


def fetch_rss(url: str, source_name: str, limit: int) -> list[dict]:
    raw = http_get_bytes(url, timeout=30, retries=2)
    content = decode_bytes(raw, prefer_win1254=False)
    root = ET.fromstring(content)
    items: list[dict] = []

    for elem in root.iter():
        t = local_tag(elem.tag)
        if t not in ("item", "entry"):
            continue
        title = ""
        link = ""
        pub_date = ""
        desc = ""
        for child in elem:
            ct = local_tag(child.tag)
            text = (child.text or "").strip()
            if ct == "title" and not title:
                title = strip_html(text)
            elif ct == "link":
                if text and not link:
                    link = text
                elif not link:
                    href = child.attrib.get("href", "").strip()
                    if href:
                        link = href
            elif ct in ("pubdate", "published", "updated") and not pub_date:
                pub_date = text
            elif ct in ("description", "summary", "content") and not desc:
                desc = strip_html(text)
        if title and link:
            items.append({
                "title": title,
                "link": link,
                "date": pub_date or datetime.datetime.now(TR_TZ).strftime("%Y-%m-%d"),
                "source": source_name,
                "description": desc[:200],
            })
        if len(items) >= limit:
            break
    return items


def fetch_previous_issue_links(repo: str, token: str) -> set[str]:
    links: set[str] = set()
    if not repo or not token:
        return links
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    for issue in data:
        body = issue.get("body") or ""
        found = re.findall(r"https?://[^\s\)\]>\"']+", body)
        for u in found:
            links.add(u.rstrip(".,;:"))
    return links


def fetch_article_text(url: str) -> str:
    raw = http_get_bytes(url, timeout=30, retries=2)
    prefer_win1254 = "resmigazete.gov.tr/eskiler/" in url.lower()
    content = decode_bytes(raw, prefer_win1254=prefer_win1254)
    parser = TextExtractor()
    parser.feed(content)
    return parser.get_text()[:1500]


def call_gemini_single(model: str, api_key: str, prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(part.get("text", "") for part in parts if isinstance(part, dict)).strip()


def call_gemini_with_retry(prompt: str, api_key: str, primary_model: str, fallback_model: str) -> tuple[str | None, str, str]:
    last_error = ""
    for attempt in range(3):
        try:
            text = call_gemini_single(primary_model, api_key, prompt)
            return text, primary_model, ""
        except Exception as exc:
            last_error = f"{primary_model} (deneme {attempt + 1}): {exc}"
            log(f"Gemini hatası: {last_error}")
            if attempt < 2:
                log("20 saniye bekleniyor...")
                time.sleep(20)

    if fallback_model and fallback_model != primary_model:
        try:
            log(f"Yedek model deneniyor: {fallback_model}...")
            text = call_gemini_single(fallback_model, api_key, prompt)
            return text, fallback_model, ""
        except Exception as exc:
            last_error = f"{last_error} | {fallback_model}: {exc}"
            log(f"Yedek model hatası: {exc}")

    return None, "", last_error


def extract_json_array(text: str):
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("Cevapta JSON dizisi bulunamadı.")
    return json.loads(text[start : end + 1])


def create_github_issue(repo: str, token: str, owner: str, title: str, body: str) -> str:
    url = f"https://api.github.com/repos/{repo}/issues"
    payload_dict: dict = {"title": title, "body": body}
    if owner:
        payload_dict["assignees"] = [owner]
    payload = json.dumps(payload_dict).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("html_url", "")


def markdown_to_simple_html(md: str, issue_url: str) -> str:
    lines = md.splitlines()
    html_lines = [
        "<html><body style='font-family: Arial, sans-serif; line-height: 1.5; color: #222;'>"
    ]
    for line in lines:
        escaped = html.escape(line)
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^\)]+)\)",
            r'<a href="\2" style="color: #0b57d0;">\1</a>',
            escaped,
        )
        escaped = re.sub(r"\*([^\*]+)\*", r"<strong>\1</strong>", escaped)
        if line.startswith("### "):
            html_lines.append(f"<h3 style='margin-top:18px; color:#111;'>{escaped[4:]}</h3>")
        elif line.startswith("## "):
            html_lines.append(f"<h2 style='margin-top:20px; color:#111;'>{escaped[3:]}</h2>")
        elif line.startswith("- ") or line.startswith("* "):
            html_lines.append(f"<p style='margin:6px 0 6px 14px;'>• {escaped[2:]}</p>")
        elif line.strip() == "":
            html_lines.append("<br>")
        else:
            html_lines.append(f"<p style='margin:6px 0;'>{escaped}</p>")
    if issue_url:
        html_lines.append(
            f"<hr><p>GitHub Issue: <a href='{html.escape(issue_url)}'>{html.escape(issue_url)}</a></p>"
        )
    html_lines.append("</body></html>")
    return "\n".join(html_lines)


def send_email(subject: str, md_body: str, issue_url: str) -> None:
    gmail_address = os.environ.get("GMAIL_ADDRESS", "").strip()
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not gmail_address or not gmail_password:
        log("Gmail bilgileri tanımlı değil, e-posta atlanıyor.")
        return

    log("E-posta gönderiliyor...")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_address
    msg["To"] = gmail_address

    plain_text = md_body
    if issue_url:
        plain_text += f"\n\nGitHub Issue: {issue_url}"
    html_text = markdown_to_simple_html(md_body, issue_url)

    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText(html_text, "html", "utf-8"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, [gmail_address], msg.as_string())
        log("E-posta başarıyla gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def format_source_status(status_lines: list[str], model_info: str = "") -> str:
    section = ["\n## Kaynak durumu"]
    for line in status_lines:
        section.append(f"- {line}")
    if model_info:
        section.append(f"- Gemini modeli: {model_info}")
    return "\n".join(section)


def main() -> None:
    now_tr = datetime.datetime.now(TR_TZ)
    today_iso = now_tr.strftime("%Y-%m-%d")
    today_tr = now_tr.strftime("%d.%m.%Y")

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"

    log("İlgi alanları okunuyor...")
    interests = read_lines("ilgi_alanlari.txt")
    if not interests:
        log("ilgi_alanlari.txt boş veya bulunamadı.")
    extra_feeds = read_lines("kaynaklar.txt")

    raw_items: list[dict] = []
    status_lines: list[str] = []

    log("Resmî Gazete okunuyor...")
    try:
        rg_items = fetch_resmi_gazete(today_iso)
        raw_items.extend(rg_items)
        msg = f"Resmî Gazete: {len(rg_items)} madde alındı"
        log(msg)
        status_lines.append(msg)
    except Exception as exc:
        msg = f"Resmî Gazete: Hata ({exc})"
        log(msg)
        status_lines.append(msg)

    log("OGM duyuruları okunuyor...")
    try:
        ogm_items = fetch_rss(
            "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml",
            "OGM Duyuru",
            15,
        )
        raw_items.extend(ogm_items)
        msg = f"OGM Duyuru RSS: {len(ogm_items)} madde alındı"
        log(msg)
        status_lines.append(msg)
    except Exception as exc:
        msg = f"OGM Duyuru RSS: Hata ({exc})"
        log(msg)
        status_lines.append(msg)

    log("Google Haberler okunuyor...")
    for interest in interests:
        encoded = urllib.parse.quote_plus(interest)
        gnews_url = f"https://news.google.com/rss/search?q={encoded}+when:1d&hl=tr&gl=TR&ceid=TR:tr"
        try:
            gn_items = fetch_rss(gnews_url, f"Google Haberler ({interest})", 5)
            raw_items.extend(gn_items)
            msg = f"Google Haberler ({interest}): {len(gn_items)} madde alındı"
            log(msg)
            status_lines.append(msg)
        except Exception as exc:
            msg = f"Google Haberler ({interest}): Hata ({exc})"
            log(msg)
            status_lines.append(msg)

    if extra_feeds:
        log("Ek RSS kaynakları okunuyor...")
        for feed_url in extra_feeds:
            domain = urllib.parse.urlparse(feed_url).netloc or feed_url
            try:
                ex_items = fetch_rss(feed_url, domain, 10)
                raw_items.extend(ex_items)
                msg = f"Ek RSS ({domain}): {len(ex_items)} madde alındı"
                log(msg)
                status_lines.append(msg)
            except Exception as exc:
                msg = f"Ek RSS ({domain}): Hata ({exc})"
                log(msg)
                status_lines.append(msg)

    log("Son 7 issue'daki bağlantılar kontrol ediliyor...")
    seen_links: set[str] = set()
    try:
        seen_links = fetch_previous_issue_links(repo, token)
        log(f"Önceki issue'larda {len(seen_links)} bağlantı bulundu.")
    except Exception as exc:
        log(f"Önceki issue'lar okunamadı: {exc}")
        status_lines.append(f"Önceki issue kontrolü: Hata ({exc})")

    unique_items: list[dict] = []
    local_seen: set[str] = set()
    for item in raw_items:
        link = item["link"].rstrip(".,;:")
        if link in local_seen or link in seen_links:
            continue
        local_seen.add(link)
        item["description"] = (item.get("description") or "")[:200]
        unique_items.append(item)
        if len(unique_items) >= 60:
            break

    log(f"Tekilleştirme sonrası toplam {len(unique_items)} madde kaldı.")

    issue_title = f"Günlük bülten - {today_tr}"

    if not unique_items:
        body = "Bugün kaynaklarda yeni bir madde bulunamadı.\n" + format_source_status(status_lines)
        issue_url = ""
        if repo and token:
            issue_url = create_github_issue(repo, token, owner, issue_title, body)
        send_email(issue_title, body, issue_url)
        return

    if not api_key:
        err_body = (
            "GEMINI_API_KEY ortam değişkeni tanımlı olmadığı için Gemini'ye ulaşılamadı.\n\n"
            "### Toplanan başlıklar (ilk 20)\n"
            + "\n".join(f"- {it['title']} [{it['source']}]" for it in unique_items[:20])
            + "\n"
            + format_source_status(status_lines)
        )
        issue_url = ""
        if repo and token:
            issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", err_body)
        send_email("Gemini'ye ulaşılamadı", err_body, issue_url)
        return

    # 1. Gemini çağrısı: Seçim
    list_text_lines = []
    for idx, item in enumerate(unique_items):
        list_text_lines.append(
            f"{idx}. Başlık: {item['title']} | Kaynak: {item['source']} | "
            f"Tarih: {item['date']} | Açıklama: {item['description']}"
        )
    selection_prompt = (
        "Aşağıda ilgi alanlarım ve son 24 saatte toplanan haber/duyuru listesi var.\n"
        "Her ilgi alanı için en ilgili en fazla 3 maddeyi seç (tüm seçim toplamda en fazla 10 madde olsun).\n"
        "Listede olmayan madde uydurma. İlgili madde yoksa o ilgi alanı için boş liste [] ver.\n"
        "Sonucu YALNIZCA geçerli bir JSON dizisi olarak döndür, başka hiçbir açıklama yazma:\n"
        '[{"ilgi_alani": "...", "maddeler": [0, 3]}]\n\n'
        "İlgi alanları:\n"
        + "\n".join(f"- {x}" for x in interests)
        + "\n\nListe:\n"
        + "\n".join(list_text_lines)
    )

    log("Gemini seçim yapıyor...")
    sel_resp, used_model_1, sel_err = call_gemini_with_retry(
        selection_prompt, api_key, primary_model, fallback_model
    )

    selection_data = None
    parse_err = ""
    if sel_resp is not None:
        try:
            selection_data = extract_json_array(sel_resp)
        except Exception as exc:
            parse_err = f"JSON ayrıştırma hatası: {exc}"

    if sel_resp is None or selection_data is None:
        reason = sel_err or parse_err
        err_body = (
            f"Gemini seçim aşamasında hata oluştu.\n\nHata: {reason}\n\n"
            "### Toplanan başlıklar (ilk 20)\n"
            + "\n".join(f"- {it['title']} [{it['source']}]" for it in unique_items[:20])
            + "\n"
            + format_source_status(status_lines, used_model_1 or "kullanılamadı")
        )
        issue_url = ""
        if repo and token:
            issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", err_body)
        send_email("Gemini'ye ulaşılamadı", err_body, issue_url)
        return

    # Seçilen maddeleri doğrula ve en fazla 10 maddeyle sınırla
    selected_groups: list[tuple[str, list[dict]]] = []
    chosen_indices: list[int] = []
    chosen_set: set[int] = set()
    for group in selection_data:
        if not isinstance(group, dict):
            continue
        area = str(group.get("ilgi_alani", "")).strip()
        raw_indices = group.get("maddeler", [])
        if not isinstance(raw_indices, list):
            continue
        group_items: list[dict] = []
        for idx in raw_indices:
            if len(chosen_indices) >= 10:
                break
            if isinstance(idx, int) and 0 <= idx < len(unique_items):
                if idx not in chosen_set:
                    chosen_set.add(idx)
                    chosen_indices.append(idx)
                group_items.append(unique_items[idx])
        selected_groups.append((area, group_items))

    total_selected = len(chosen_indices)
    log(f"Gemini {total_selected} madde seçti.")

    if total_selected == 0:
        empty_body = (
            "\n".join(f"### {area}\nBugün yeni bir şey yok.\n" for area in interests)
            + format_source_status(status_lines, f"seçim={used_model_1}, özet=yapılmadı")
        )
        issue_url = ""
        if repo and token:
            issue_url = create_github_issue(repo, token, owner, issue_title, empty_body)
        send_email(issue_title, empty_body, issue_url)
        return

    log("Seçim çağrısı sonrası 5 saniye bekleniyor...")
    time.sleep(5)

    # 4. Seçilen maddelerin içeriğini getir
    log("Seçilen maddelerin içerikleri alınıyor...")
    article_texts: dict[int, str] = {}
    for idx in chosen_indices:
        item = unique_items[idx]
        try:
            text = fetch_article_text(item["link"])
            article_texts[idx] = text if text else f"{item['title']}. {item['description']}"
        except Exception:
            article_texts[idx] = f"{item['title']}. {item['description']}"

    # 5. Gemini çağrısı: Özet
    summary_payload_lines = []
    for area, group_items in selected_groups:
        summary_payload_lines.append(f"\nİlgi alanı: {area}")
        if not group_items:
            summary_payload_lines.append("  (Bu ilgi alanı için seçilen madde yok.)")
            continue
        for item in group_items:
            orig_idx = unique_items.index(item)
            summary_payload_lines.append(
                f"- Başlık: {item['title']}\n"
                f"  Bağlantı: {item['link']}\n"
                f"  Kaynak: {item['source']}\n"
                f"  Tarih: {item['date']}\n"
                f"  Metin: {article_texts.get(orig_idx, item['description'])}"
            )

    summary_prompt = (
        "Aşağıdaki ilgi alanları ve seçilmiş maddelere göre Türkçe günlük bir bülten (Markdown) yaz.\n"
        "Kurallar:\n"
        "- Her ilgi alanı bir ara başlık olsun (### İlgi Alanı).\n"
        "- Her madde tam şu biçimde olsun: *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "  Altında 2-3 cümlelik Türkçe özet yaz; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için yalnızca 'Bugün yeni bir şey yok.' yaz.\n"
        "- Yalnızca verilen metinlere dayan, bilgi uydurma.\n"
        "- Başlıkları ve bağlantıları aynen koru.\n"
        "- Yabancı dildeki haberleri Türkçe özetle.\n\n"
        + "\n".join(summary_payload_lines)
    )

    log("Gemini bülteni özetliyor...")
    summary_resp, used_model_2, sum_err = call_gemini_with_retry(
        summary_prompt, api_key, primary_model, fallback_model
    )

    if summary_resp is None:
        err_body = (
            f"Gemini özet aşamasında hata oluştu.\n\nHata: {sum_err}\n\n"
            "### Seçilen başlıklar\n"
            + "\n".join(f"- [{unique_items[i]['title']}]({unique_items[i]['link']})" for i in chosen_indices)
            + "\n"
            + format_source_status(status_lines, f"seçim={used_model_1}, özet=başarısız")
        )
        issue_url = ""
        if repo and token:
            issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", err_body)
        send_email("Gemini'ye ulaşılamadı", err_body, issue_url)
        return

    model_summary = f"seçim={used_model_1}, özet={used_model_2}"
    final_body = summary_resp.strip() + "\n" + format_source_status(status_lines, model_summary)

    log("GitHub issue oluşturuluyor...")
    issue_url = ""
    if repo and token:
        issue_url = create_github_issue(repo, token, owner, issue_title, final_body)
        log(f"Issue oluşturuldu: {issue_url}")
    else:
        log("GITHUB_REPOSITORY veya GITHUB_TOKEN eksik; issue açılamadı.")

    send_email(issue_title, final_body, issue_url)
    log("Gece ajanı tamamlandı.")


if __name__ == "__main__":
    main()
