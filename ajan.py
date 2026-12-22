import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
from email.message import EmailMessage
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = False

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style", "noscript"):
            self.skip = True

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style", "noscript"):
            self.skip = False
        if tag.lower() in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def get_text(self):
        text = " ".join("".join(self.parts).split())
        return html.unescape(text)


class ResmiGazeteParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self._depth = 0
        self._in_item = False
        self._in_anchor = False
        self._href = ""
        self._text = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        tag_l = tag.lower()
        if tag_l == "div":
            cls = attr_map.get("class", "")
            if self._in_item:
                self._depth += 1
            elif "fihrist-item" in cls.split():
                self._in_item = True
                self._depth = 1
        elif self._in_item and tag_l == "a" and not self._in_anchor:
            href = attr_map.get("href", "").strip()
            if href:
                self._in_anchor = True
                self._href = href
                self._text = []

    def handle_endtag(self, tag):
        tag_l = tag.lower()
        if self._in_item and tag_l == "a" and self._in_anchor:
            title = re.sub(r"^[\s–\-—]+", "", html.unescape("".join(self._text))).strip()
            title = " ".join(title.split())
            if title:
                url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", self._href)
                self.items.append((title, url))
            self._in_anchor = False
            self._href = ""
            self._text = []
        elif self._in_item and tag_l == "div":
            self._depth -= 1
            if self._depth <= 0:
                self._in_item = False
                self._depth = 0

    def handle_data(self, data):
        if self._in_anchor:
            self._text.append(data)


def log(msg):
    print(msg, flush=True)


def get_turkey_now():
    tz = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime.now(tz)


def fetch_bytes(url, timeout=30, retries=2, headers=None, method="GET", data=None):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{url} -> {last_err}")


def decode_html(raw_bytes, url):
    if "/eskiler/" in url:
        return raw_bytes.decode("windows-1254", errors="replace")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("windows-1254", errors="replace")


def html_to_text(html_str):
    parser = TextExtractor()
    parser.feed(html_str)
    return parser.get_text()


def clean_summary(text):
    text = html_to_text(text or "")
    return text[:200]


def read_interests(path="ilgi_alanlari.txt"):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def read_extra_feeds(path="kaynaklar.txt"):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_items(xml_bytes, source_name, limit, today_str):
    items = []
    root = ET.fromstring(xml_bytes)
    entries = root.findall(".//item")
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for entry in entries[:limit]:
        title = ""
        link = ""
        pub_date = today_str
        desc = ""

        title_el = entry.find("title")
        if title_el is None:
            title_el = entry.find("{http://www.w3.org/2005/Atom}title")
        if title_el is not None and title_el.text:
            title = " ".join(html.unescape(title_el.text).split())

        link_el = entry.find("link")
        if link_el is not None:
            if link_el.text and link_el.text.strip():
                link = link_el.text.strip()
            elif link_el.attrib.get("href"):
                link = link_el.attrib["href"].strip()
        if not link:
            atom_link = entry.find("{http://www.w3.org/2005/Atom}link")
            if atom_link is not None:
                link = atom_link.attrib.get("href", "").strip()

        for tag_name in ("pubDate", "published", "updated", "{http://www.w3.org/2005/Atom}updated"):
            d_el = entry.find(tag_name)
            if d_el is not None and d_el.text and d_el.text.strip():
                pub_date = d_el.text.strip()[:25]
                break

        for tag_name in ("description", "summary", "{http://www.w3.org/2005/Atom}summary"):
            s_el = entry.find(tag_name)
            if s_el is not None and s_el.text:
                desc = clean_summary(s_el.text)
                break

        if title and link:
            items.append({
                "title": title,
                "url": link,
                "date": pub_date,
                "source": source_name,
                "summary": desc,
            })
    return items


def fetch_seen_urls(repo, token):
    seen = set()
    if not repo or not token:
        return seen
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    raw = fetch_bytes(url, timeout=30, retries=2, headers=headers)
    issues = json.loads(raw.decode("utf-8"))
    url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
    for issue in issues:
        body = issue.get("body") or ""
        for match in url_pattern.findall(body):
            seen.add(match.rstrip(".,;"))
    return seen


def collect_items(interests, extra_feeds, today_tr):
    statuses = []
    collected = []
    date_param = today_tr.strftime("%Y-%m-%d")
    date_display = today_tr.strftime("%d.%m.%Y")

    log("Resmî Gazete okunuyor...")
    rg_url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_param}"
    try:
        raw = fetch_bytes(rg_url)
        html_str = decode_html(raw, rg_url)
        parser = ResmiGazeteParser()
        parser.feed(html_str)
        rg_items = [
            {
                "title": title,
                "url": link,
                "date": date_display,
                "source": "Resmî Gazete",
                "summary": "",
            }
            for title, link in parser.items
        ]
        collected.extend(rg_items)
        statuses.append(f"Resmî Gazete: {len(rg_items)} madde")
        log(f"{len(rg_items)} madde alındı")
    except Exception as exc:
        statuses.append(f"Resmî Gazete: HATA ({exc})")
        log(f"Resmî Gazete hatası: {exc}")

    log("OGM RSS okunuyor...")
    ogm_url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        raw = fetch_bytes(ogm_url)
        ogm_items = parse_rss_items(raw, "OGM Duyurular", 15, date_display)
        collected.extend(ogm_items)
        statuses.append(f"OGM Duyurular: {len(ogm_items)} madde")
        log(f"{len(ogm_items)} madde alındı")
    except Exception as exc:
        statuses.append(f"OGM Duyurular: HATA ({exc})")
        log(f"OGM hatası: {exc}")

    for interest in interests:
        log(f"Google Haberler aranıyor: {interest}...")
        query = urllib.parse.quote_plus(f"{interest} when:1d")
        gn_url = f"https://news.google.com/rss/search?q={query}&hl=tr&gl=TR&ceid=TR:tr"
        try:
            raw = fetch_bytes(gn_url)
            gn_items = parse_rss_items(raw, f"Google Haberler ({interest})", 5, date_display)
            collected.extend(gn_items)
            statuses.append(f"Google Haberler [{interest}]: {len(gn_items)} madde")
            log(f"{len(gn_items)} madde alındı")
        except Exception as exc:
            statuses.append(f"Google Haberler [{interest}]: HATA ({exc})")
            log(f"Google Haberler hatası ({interest}): {exc}")

    for feed_url in extra_feeds:
        log(f"Ek RSS okunuyor: {feed_url}...")
        try:
            raw = fetch_bytes(feed_url)
            source_label = urllib.parse.urlparse(feed_url).netloc or feed_url
            feed_items = parse_rss_items(raw, source_label, 10, date_display)
            collected.extend(feed_items)
            statuses.append(f"RSS [{source_label}]: {len(feed_items)} madde")
            log(f"{len(feed_items)} madde alındı")
        except Exception as exc:
            statuses.append(f"RSS [{feed_url}]: HATA ({exc})")
            log(f"RSS hatası ({feed_url}): {exc}")

    return collected, statuses


def deduplicate_and_cap(items, seen_urls, cap=60):
    deduped = []
    seen_now = set()
    for item in items:
        url = item["url"].rstrip(".,;")
        if url in seen_now or url in seen_urls:
            continue
        seen_now.add(url)
        item["url"] = url
        item["summary"] = (item.get("summary") or "")[:200]
        deduped.append(item)
        if len(deduped) >= cap:
            break
    return deduped


def call_gemini_once(model_name, api_key, prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt}
                ]
            }
        ]
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    raw = fetch_bytes(url, timeout=180, retries=0, headers=headers, method="POST", data=body)
    data = json.loads(raw.decode("utf-8"))
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError("Boş candidates yanıtı")
    content = candidates[0].get("content") or {}
    parts = content.get("parts") or []
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
    combined = "".join(texts).strip()
    if not combined:
        raise RuntimeError("Boş metin yanıtı")
    return combined


def call_gemini_with_retry(prompt, primary_model, fallback_model, api_key):
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY tanımlı değil")
    last_err = None
    for attempt in range(3):
        try:
            text = call_gemini_once(primary_model, api_key, prompt)
            return text, primary_model, None
        except Exception as exc:
            last_err = exc
            log(f"Gemini denemesi {attempt + 1} başarısız ({primary_model}): {exc}")
            if attempt < 2:
                time.sleep(20)
    try:
        text = call_gemini_once(fallback_model, api_key, prompt)
        return text, fallback_model, f"Birincil model ({primary_model}) hata verdi ({last_err}); yedek model kullanıldı."
    except Exception as fb_err:
        raise RuntimeError(f"Birincil ({primary_model}): {last_err} | Yedek ({fallback_model}): {fb_err}")


def extract_json_array(text):
    start = text.find("[")
    if start == -1:
        raise ValueError("JSON dizisi bulunamadı")
    depth = 0
    in_str = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:idx + 1])
    raise ValueError("Tamamlanmamış JSON dizisi")


def fetch_page_excerpt(url):
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        html_str = decode_html(raw, url)
        text = html_to_text(html_str)
        return text[:1500]
    except Exception:
        return ""


def create_github_issue(repo, token, owner, title, body):
    if not repo or not token:
        log("GITHUB_REPOSITORY veya GITHUB_TOKEN eksik; issue açılamadı.")
        return ""
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload = {
        "title": title,
        "body": body,
    }
    if owner:
        payload["assignees"] = [owner]
    raw = fetch_bytes(
        url,
        timeout=30,
        retries=2,
        headers=headers,
        method="POST",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )
    res = json.loads(raw.decode("utf-8"))
    return res.get("html_url", "")


def send_email_digest(gmail_addr, app_password, subject, markdown_body, issue_url):
    if not gmail_addr or not app_password:
        log("Gmail ortam değişkenleri yok; e-posta atlandı.")
        return
    clean_pw = "".join(app_password.split())
    plain_text = markdown_body
    if issue_url:
        plain_text += f"\n\nGitHub Issue: {issue_url}"

    escaped_body = html.escape(markdown_body)
    escaped_body = re.sub(
        r"\*\*\[([^\]]+)\]\((https?://[^\)]+)\)\*\*",
        r'<strong><a href="\2">\1</a></strong>',
        escaped_body,
    )
    escaped_body = re.sub(
        r"^### (.+)$",
        r"<h3>\1</h3>",
        escaped_body,
        flags=re.MULTILINE,
    )
    escaped_body = escaped_body.replace("\n", "<br>\n")
    issue_html = f'<p><a href="{html.escape(issue_url)}">GitHub Issue bağlantısı</a></p>' if issue_url else ""
    html_text = f"<html><body>{escaped_body}{issue_html}</body></html>"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_addr
    msg["To"] = gmail_addr
    msg.set_content(plain_text)
    msg.add_alternative(html_text, subtype="html")

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(gmail_addr, clean_pw)
            server.send_message(msg)
        log("E-posta gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def main():
    today_tr = get_turkey_now()
    date_display = today_tr.strftime("%d.%m.%Y")
    issue_title = f"Günlük bülten - {date_display}"

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
    api_key = os.environ.get("GEMINI_API_KEY", "")
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen")
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash")
    gmail_addr = os.environ.get("GMAIL_ADDRESS", "")
    gmail_pw = os.environ.get("GMAIL_APP_PASSWORD", "")

    log("İlgi alanları ve kaynaklar okunuyor...")
    interests = read_interests()
    extra_feeds = read_extra_feeds()

    seen_urls = set()
    try:
        log("Önceki issue bağlantıları kontrol ediliyor...")
        seen_urls = fetch_seen_urls(repo, token)
    except Exception as exc:
        log(f"Önceki issue kontrolü atlandı: {exc}")

    raw_items, statuses = collect_items(interests, extra_feeds, today_tr)
    items = deduplicate_and_cap(raw_items, seen_urls, cap=60)
    log(f"Tekilleştirme sonrası {len(items)} madde kaldı.")

    status_section = "\n## Kaynak durumu\n" + "\n".join(f"- {s}" for s in statuses)

    if not items:
        body = f"Son 24 saatte yeni madde bulunamadı.{status_section}"
        issue_url = create_github_issue(repo, token, owner, issue_title, body)
        send_email_digest(gmail_addr, gmail_pw, issue_title, body, issue_url)
        return

    numbered_list = [
        {
            "no": idx + 1,
            "title": it["title"],
            "source": it["source"],
            "date": it["date"],
            "summary": it["summary"],
        }
        for idx, it in enumerate(items)
    ]

    selection_prompt = (
        "Aşağıdaki ilgi alanları ve numaralı haber listesi için seçim yap.\n"
        "Her ilgi alanı için en ilgili en fazla 3 madde seç (toplamda en fazla 10 madde).\n"
        "Listede olmayan numara uydurma.\n"
        "Yalnızca şu JSON formatında yanıt ver, başka açıklama yazma:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(numbered_list, ensure_ascii=False)}"
    )

    log("Gemini seçim yapıyor...")
    used_model = primary_model
    model_note = ""
    try:
        sel_text, used_model, note = call_gemini_with_retry(
            selection_prompt, primary_model, fallback_model, api_key
        )
        if note:
            model_note = f"\n- Model notu: {note}"
        selections = extract_json_array(sel_text)
    except Exception as exc:
        log(f"Gemini seçim hatası: {exc}")
        preview = "\n".join(
            f"{i + 1}. {it['title']} [{it['source']}] ({it['url']})"
            for i, it in enumerate(items[:20])
        )
        report_title = f"Gemini'ye ulaşılamadı - {date_display}"
        report_body = (
            f"Hata: {exc}\n"
            f"Model: {primary_model} (yedek: {fallback_model})\n"
            f"{status_section}\n\n"
            f"## Toplanan başlıklar (en fazla 20)\n{preview}"
        )
        issue_url = create_github_issue(repo, token, owner, report_title, report_body)
        send_email_digest(gmail_addr, gmail_pw, report_title, report_body, issue_url)
        return

    time.sleep(6)

    grouped_payload = []
    chosen_indices = []
    for entry in selections:
        interest_name = str(entry.get("ilgi_alani", "")).strip()
        nums = entry.get("maddeler") or []
        valid_nums = []
        for n in nums:
            if isinstance(n, int) and 1 <= n <= len(items) and n not in chosen_indices:
                valid_nums.append(n)
                chosen_indices.append(n)
                if len(chosen_indices) >= 10:
                    break
        grouped_payload.append({"ilgi_alani": interest_name, "nums": valid_nums})
        if len(chosen_indices) >= 10:
            break

    if not chosen_indices:
        body = f"Seçilecek uygun madde bulunamadı.{status_section}"
        issue_url = create_github_issue(repo, token, owner, issue_title, body)
        send_email_digest(gmail_addr, gmail_pw, issue_title, body, issue_url)
        return

    log(f"{len(chosen_indices)} madde için sayfa içerikleri çekiliyor...")
    excerpts = {}
    for idx in chosen_indices:
        item = items[idx - 1]
        page_text = fetch_page_excerpt(item["url"])
        excerpts[idx] = page_text if page_text else (item["summary"] or item["title"])

    summary_items = []
    for grp in grouped_payload:
        grp_items = []
        for idx in grp["nums"]:
            it = items[idx - 1]
            grp_items.append({
                "title": it["title"],
                "url": it["url"],
                "source": it["source"],
                "date": it["date"],
                "text": excerpts[idx],
            })
        summary_items.append({
            "ilgi_alani": grp["ilgi_alani"],
            "maddeler": grp_items,
        })

    all_interest_names = interests if interests else [g["ilgi_alani"] for g in summary_items]

    summary_prompt = (
        "Yalnızca verilen metinlere dayan, bilgi uydurma. "
        "Başlıkları ve bağlantıları aynen koru. "
        "Yabancı dildeki haberleri Türkçe özetle.\n"
        "Şu Markdown biçiminde bir günlük bülten yaz:\n"
        "- Her ilgi alanı bir ara başlık (### ...).\n"
        "- Her madde: **[Başlık](bağlantı)** [Kaynak adı] · tarih, altında 2-3 cümlelik Türkçe özet; "
        "son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için 'Bugün yeni bir şey yok.' yaz.\n\n"
        f"Tüm ilgi alanları: {json.dumps(all_interest_names, ensure_ascii=False)}\n\n"
        f"Seçilen içerikler:\n{json.dumps(summary_items, ensure_ascii=False)}"
    )

    log("Gemini özet hazırlıyor...")
    try:
        bulletin, used_model, note = call_gemini_with_retry(
            summary_prompt, primary_model, fallback_model, api_key
        )
        if note:
            model_note = f"\n- Model notu: {note}"
    except Exception as exc:
        log(f"Gemini özet hatası: {exc}")
        preview = "\n".join(
            f"{i + 1}. {it['title']} [{it['source']}] ({it['url']})"
            for i, it in enumerate(items[:20])
        )
        report_title = f"Gemini'ye ulaşılamadı - {date_display}"
        report_body = (
            f"Hata: {exc}\n"
            f"Model: {primary_model} (yedek: {fallback_model})\n"
            f"{status_section}\n\n"
            f"## Toplanan başlıklar (en fazla 20)\n{preview}"
        )
        issue_url = create_github_issue(repo, token, owner, report_title, report_body)
        send_email_digest(gmail_addr, gmail_pw, report_title, report_body, issue_url)
        return

    final_body = (
        f"{bulletin.strip()}\n"
        f"{status_section}\n"
        f"- Kullanılan model: {used_model}{model_note}"
    )

    log("GitHub issue açılıyor...")
    issue_url = create_github_issue(repo, token, owner, issue_title, final_body)
    if issue_url:
        log(f"Issue açıldı: {issue_url}")

    log("E-posta kontrol ediliyor...")
    send_email_digest(gmail_addr, gmail_pw, issue_title, final_body, issue_url)


if __name__ == "__main__":
    main()
