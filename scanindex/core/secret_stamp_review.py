"""Review only candidates rejected by the document-start classifier."""
import re
import unicodedata

from scanindex.core.kie.inference_pipeline import _strip_accents_upper

# Only consult this vocabulary at a physical line boundary. A document about
# confidentiality may itself have a genuine stamp.
_BEFORE = frozenset("""
BẢO BÍ ĐỘ GIẢI GIỮ LỘ KÍN THÂN CƠ TUYÊN PHIÊN
ONG ĐƯỜNG NƯỚC GAN TÚI DỊCH SỎI VIÊM RỈ TIẾT HÚT RÓT HOA TRĂNG
BỀ BỘ BỐN CÓ CẠNH ĐỐI GƯƠNG KHUÔN NÉT SẮC SẤP NGỬA RA VẮNG GẶP
TRƯỚC SAU TRÊN DƯỚI HAI MỘT MỌI CÁC NHIỀU TOÀN ĐỦ VỀ TIỀN ĐỨNG
CHE ĐỔI QUA THAY ĐẠI NGANG TRỰC DỐI TÁI XANH ĐẸP NHẴN SÁNG
NỞ ĐẦY PHỦ RỬA GIÁP XUẤT NỔI NGƯỢNG MÁT NÓNG CHÓNG TRẢ ÁP LẬT
GÓP HỌP CUỘC ĐIỂM LÊN THỂ DANH HIỆN ĐẦU ĐI ĐỔ THẲNG CÙNG
""".split())
_AFTER = frozenset("""
MÃ DANH KHẨU ĐỘ NGỌT ONG MÍA GẤU CÁ TẾ BÒ NHÂN HOA ĐẮNG THIẾT
VỤ THÁM LỆNH BÁO TIN THƯ ĐIỆN ƯỚC NGỮ HIỆU TỰ ĐÀM GỬI KHU
TÔNG TIẾP PHÁP THẤT ĐẠO THUẬT TRUYỀN NGHỊ CHỈ HÀM MẠNG
NHÀ QUỐC QUÂN CÔNG KINH THÔNG AN DỮ CỦA TRONG TẠI VÀ CHO THEO
TRẬN TRỜI ĐẤT NƯỚC BẰNG HÀNG TIỀN PHẲNG ĐƯỜNG SÀN TRĂNG BIỂN
CẮT ĐỨNG NGANG SAU TRƯỚC TRÊN DƯỚI TRÁI PHẢI NGOÀI BÊN
CHÍNH PHỤ TÍCH TIÊU HẠN MẠNH YẾU KHÁC THỨ CƠ XÃ KỸ
NẠ GƯƠNG BÀN VẢI GIẤY NGƯỜI MŨI NÀY ĐÓ TỐT XẤU ĐẠT CẦU HỒ
SÔNG RUỘNG ĐÊ ĐỊA HÌNH ĐỒNG DÂN PHỐ LƯNG KÍNH ĐÁ TƯỜNG
ĐẦM CÔNG VIỆC LÝ NỔI HẠI LỢI HỒNG SÁNG TRẮNG MÀY TÂM
""".split())
_FOLDED = {words: frozenset(map(_strip_accents_upper, words)) for words in (_BEFORE, _AFTER)}
# A nearby document heading is evidence for the stamp, even when its
# first word alone also belongs to a common phrase (mặt kính, mật công...).
_HEADER = re.compile(
    r"^\s*(?:S[ốóôo6](?=\s|[.:\d]|$)|CỘNG H(?:ÒA|OÀ)|Độc lập|ỦY BAN|BỘ |QUYẾT ĐỊNH|"
    r"THÔNG BÁO|KÍNH GỬI\b|CÔNG VĂN\b|CÔNG AN\b|BÁO CÁO\b|THÔNG TƯ\b|"
    r"BỘ TRƯỞNG\b|TỜ TRÌNH\b|V/v\b|KẾ HOẠCH\b|NGHỊ QUYẾT\b|CHỈ THỊ\b)",
    re.I,
)
_NUMBER = re.compile(
    r"^SO\s*[:.]?\s*\d+(?:\s*[/.-]\s*[A-Z0-9Đ]+)*\s*[/\-]\s*"
    r"(?:(TOI|TUYET)\s+)?MAT[.)]*$"
)
_MARK = re.compile(r"(?:(TỐI|TOI|TUYỆT|TUYET)\s+)?(MẬT|MAT|MÂT|MẶT)")
_LEVELS = {"TOI": "TỐI MẬT", "TUYET": "TUYỆT MẬT", "": "MẬT"}


def _box(line):
    b = line.get("bbox") or ()
    if len(b) == 4 and b[2] > b[0] and b[3] > b[1]:
        return b
    if all(isinstance(line.get(k), (int, float)) for k in ("x0", "y0", "x1", "y1")):
        x, y, r, b = (line[k] for k in ("x0", "y0", "x1", "y1"))
        if x < r and y < b:
            return x, y, r, b
    return None


def _context(lines, candidate, single):
    """Inspect neighbouring fragments, never blacklist an entire issuing body."""
    x, y, r, b = _box(candidate)
    h = b - y
    prefix = ""
    for other in lines:
        bounds = _box(other)
        if other is candidate or not bounds:
            continue
        left, top, right, bottom = bounds
        raw = (other.get("text") or "").strip()
        if abs(top-y) > 9*h:
            continue
        same = min(b, bottom) - max(y, top) > .45*min(h, bottom-top)
        gap = max(x-right, left-r)
        before = left < x if same else top < y
        folded = " ".join(re.findall(r"\w+", _strip_accents_upper(raw)))
        # A trailing fragment of a curved seal or a broken header. TRAN alone
        # can also be a surname, so require direction and local geometry.
        if single and not before and gap <= 3*h and top-b <= 2*h:
            if re.match(r"^TRAN(?: TO(?: QUOC)?(?: VIET NAM)?)?$", folded):
                return None
        if single and gap <= 2*h and max(y-bottom, top-b) <= 1.5*h:
            if re.fullmatch(r"(?:UB)?MTTQ(?:VN)?", folded.replace(" ", "")):
                return None
        if same:
            # A distant date or an independent column is not part of the stamp.
            if gap > 1.35*h:
                continue
        elif max(y-bottom, top-b) > .55*h or gap > h:
            continue
        words = re.findall(r"\w+", unicodedata.normalize("NFC", raw).upper())
        if not words:
            continue
        if single and before and raw in {"TỐI", "TUYỆT", "TOI", "TUYET"} and (same or abs(x-left) <= h):
            prefix = folded
            continue
        if same:
            return None
        if _HEADER.match(raw) and not re.search(r"\b(?:bảo|bí|độ|giải)\s*$", raw, re.I):
            continue
        if before and (words[-1] == "ĐAU" or
                       " ".join(folded.split()[-2:]) in {"MOT SO", "THONG TIN", "VAN BAN"}):
            return None
        word = words[-1] if before else words[0]
        vocab = _BEFORE if before else _AFTER
        if single and (word in vocab or (word.isascii() and word in _FOLDED[vocab])):
            return None
    return prefix


def most_sensitive(keywords):
    """Prefer the highest classification, then the earliest occurrence."""
    levels = set(keywords)
    return next((v for v in ("TUYỆT MẬT", "TỐI MẬT", "MẬT") if v in levels), None)


def _candidate(page, line):
    text = unicodedata.normalize("NFC", line.get("text") or "").strip()
    if "M" not in text or "T" not in text:
        return None
    text = re.sub(r"(?<!\w)M\s+Ậ\s+T(?!\w)", "MẬT", text)
    text = text.replace("–", "-").replace("—", "-")
    mark = _MARK.fullmatch(text.strip(" .-()[]:«»"))
    if not mark:
        if len(text) > 180 or not re.search(r"\b(?:MẬT|MAT|MÂT)[.)]*$", text):
            return None
        number = _NUMBER.fullmatch(_strip_accents_upper(text))
        return _LEVELS[number[1] or ""] if number else None

    prefix = _strip_accents_upper(mark[1] or "")
    box = _box(line)
    if not box:
        return None
    x, y, r, b = box
    width, height = page.get("width"), page.get("height")
    if not width or not height or width <= 0 or height <= 0:
        return None
    # A+B, inclusive. Document-number suffixes above are a separate rule.
    if not (0 <= (x+r)/2 <= .60*width and 0 <= (y+b)/2 <= .50*height):
        return None
    # A compact, aligned enumeration of all three levels is a list, not a stamp.
    levels = {_LEVELS[prefix]}
    for other in page["lines"]:
        bounds = _box(other)
        if not bounds or abs(bounds[0] - x) > b-y or abs(bounds[1] - y) > 3*(b-y):
            continue
        levels.add((other.get("text") or "").strip())
    if all(level in levels for level in _LEVELS.values()):
        return None
    neighbour = _context(page["lines"], line, not prefix)
    return None if neighbour is None else _LEVELS[prefix or neighbour]


def assess_page(page):
    """Only called after a document start was rejected."""
    return most_sensitive(_candidate(page, line) for line in page.get("lines") or [])
