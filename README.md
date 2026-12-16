# ScanIndex

ScanIndex là ứng dụng Windows để số hóa, lưu trữ và tra cứu văn bản hành chính
tiếng Việt. Ứng dụng chạy trên CPU, không cần GPU.

## Quy trình xử lý

```
PDF quét hoặc PDF điện tử
   → Xoay trang, chỉnh nghiêng và xác định hướng chữ
   → Nhận dạng văn bản ngoại tuyến (OCR, Chrome ScreenAI)
   → Sửa lỗi nhận dạng (CTranslate2, distilled-protonx)
   → Phân tích bố cục và bảng biểu (DocLayout-YOLO, GMFT, Docling TableFormer)
   → Trích xuất thông tin (KIE, LayoutLMv3)
   → Tạo PDF/A và ký số (pyHanko, kho chứng thư Windows, TSA)
   → Xuất PDF có thể tìm kiếm và DOCX
   → Lập chỉ mục để tìm kiếm toàn văn và lọc kết quả (Tantivy, SQLite)
```

## Chức năng chính

- **Chuyển PDF sang Word** — Kéo thả bản quét để xuất DOCX hoặc PDF có thể tìm kiếm.
- **Số hóa lưu trữ** — Dùng LightGBM để xác định trang đầu và tách từng văn bản, sau đó trích xuất thông tin, ký số và đóng gói hồ sơ.
- **Kho lưu trữ** — Tìm theo nội dung hoặc thông tin văn bản.
- **Đo độ chính xác OCR** — So sánh với bản chuẩn để tính tỷ lệ lỗi ký tự (CER) và tỷ lệ lỗi từ (WER).
- **Rà soát tài liệu mật** — Nhận dạng dấu MẬT, TỐI MẬT và TUYỆT MẬT trên trang đầu. Các trường hợp cần kiểm tra thêm được xếp vào nhóm **Nghi mật**.
- **Công cụ hỗ trợ** — Các tiện ích bổ sung.

## Bản quyền Chrome ScreenAI

**Bản chạy trực tiếp trên [GitHub Releases](https://github.com/welcomyou/scanindex/releases/latest) đã kèm Chrome ScreenAI** (`chrome_screen_ai.dll`) để nhận dạng văn bản ngoại tuyến.

Chrome ScreenAI là thành phần của bên thứ ba, nằm ngoài phạm vi giấy phép
của ScanIndex. Việc đóng gói kèm thư viện không cấp thêm quyền sử dụng,
phân phối lại hoặc thương mại hóa ScreenAI.

Dự án phục vụ **số hóa tài liệu nội bộ, không thương mại**. Trước khi phân
phối lại bản có chứa ScreenAI hoặc sử dụng cho mục đích thương mại, cần
xác nhận có đủ quyền theo các điều khoản áp dụng của Google.

Xem [Điều khoản dịch vụ của Google](https://policies.google.com/terms) và
[Điều khoản bổ sung của Chrome và ChromeOS](https://www.google.com/chrome/terms/).

## Cài đặt từ mã nguồn

Khuyến nghị dùng Python 3.12 trên Windows.

```powershell
git clone https://github.com/welcomyou/scanindex.git
cd scanindex
py -3.12 -m venv .venv_build
.\.venv_build\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Tải mô hình (khoảng 2,1 GB)

```powershell
python scripts\download_offline_models.py
```

[Chương trình tải mô hình](scripts/download_offline_models.py) tải các phiên bản đã chỉ định từ Hugging Face vào `models/`. Nếu mã SHA-256 của tệp không khớp, chương trình dừng và báo lỗi `ModelIntegrityError`.

Khi chạy từ mã nguồn, nếu thiếu ScreenAI, ứng dụng có thể [tải thư viện từ Google](scanindex/core/ocr/screen_ai_downloader.py) và kiểm tra mã SHA-256 cùng chữ ký Authenticode.

Kiểm tra cấu hình đường dẫn và mã SHA-256 mà không tải tệp.

```powershell
python scripts\download_offline_models.py --validate-config
```

Cập nhật mã SHA-256 sau khi huấn luyện và tải lại mô hình lên Hugging Face.

```powershell
python scripts\refresh_model_hashes.py --apply
```

### Chạy ứng dụng

```powershell
python ocr_app.py
```

## Đóng gói bản chạy trực tiếp

```powershell
.\build_portable.bat
```

Khi phát hành trên GitHub, chỉ nén thư mục `dist/ScanIndex-<version>/` vừa tạo thành tệp `.7z`. Gói phát hành chỉ kèm cấu hình mẫu (`.example`).

Phiên bản được xác định từ nhãn Git theo quy ước SemVer. Xem [cấu hình đóng gói](Lightweight_OCR.spec), [cách xác định phiên bản](scanindex/infra/version.py) và [hướng dẫn phát hành](BUILD_AND_VERSIONING.md).

## Cập nhật phiên bản

Đóng ứng dụng và sao lưu dữ liệu. Giải nén bản mới rồi chép đè vào thư mục cũ, giữ lại các tệp dữ liệu hiện có.

Nếu dùng thư mục mới, chép các mục sau từ bản cũ trước khi mở ứng dụng lần đầu (nếu có).

- `repository/` — Toàn bộ kho mặc định. Nếu dùng kho bên ngoài, giữ nguyên kho và kiểm tra đường dẫn.
- `scan_progress/` — Lịch sử và tiến độ rà soát. Giữ nguyên đường dẫn thư mục đã quét.
- `settings*.ini` — Cấu hình ứng dụng.
- `config/sign_settings*.json`, `config/sign_templates*.json`, `config/sign_stamp_images/` — Cấu hình ký số, mẫu chữ ký và ảnh dấu.
- `ignored_words*.txt` — Danh sách từ bỏ qua.
- `logs/` — Nhật ký (tùy chọn).

Nếu đã đặt `SCANINDEX_BASE_DIR`, lấy dữ liệu từ thư mục đó. Giữ lại cả kết quả đã xuất và hồ sơ đang xử lý trong thư mục cũ.

## Cấu trúc

| Thư mục | Vai trò |
|---|---|
| [scanindex/app/](scanindex/app/) | Khởi động ứng dụng |
| [scanindex/core/](scanindex/core/) | Nhận dạng, sửa lỗi, trích xuất thông tin, xử lý bảng và tra cứu |
| [scanindex/ui/](scanindex/ui/) | Giao diện PySide6 |
| [scanindex/infra/](scanindex/infra/) | Đường dẫn, hồ sơ Chrome và hỗ trợ đa ngôn ngữ |
| [scanindex/tools/](scanindex/tools/) | Công cụ dòng lệnh |
| [config/](config/) | Cấu hình ký số và mẫu chữ ký |
| [assets/](assets/) | Biểu tượng và tệp mẫu `MetaDuLieu.xlsx` |
| [scripts/](scripts/) | Tải mô hình, cập nhật mã SHA-256 và đo hiệu năng |
| [train-convert/](train-convert/) | Tài liệu kỹ thuật và mã huấn luyện, chuyển đổi mô hình |
| [tests/](tests/) | Kiểm thử tự động |

## Mô hình

Xem [bộ sưu tập mô hình trên Hugging Face](https://huggingface.co/collections/welcomyou/scanindex).

| Kho mô hình | Chức năng | Trạng thái |
|---|---|---|
| [welcomyou/layoutlmv3-vn-admin-kie](https://huggingface.co/welcomyou/layoutlmv3-vn-admin-kie) | Trích xuất thông tin văn bản hành chính | Đang dùng |
| [welcomyou/distilled-protonx-vn-correction-ct2](https://huggingface.co/welcomyou/distilled-protonx-vn-correction-ct2) | Sửa lỗi nhận dạng | Đang dùng |
| [welcomyou/lightgbm-vn-page-splitter](https://huggingface.co/welcomyou/lightgbm-vn-page-splitter) | Xác định trang đầu văn bản và trang ký | Đang dùng |
| [welcomyou/doclayout-yolo-onnx-dynamic](https://huggingface.co/welcomyou/doclayout-yolo-onnx-dynamic) | Phân tích bố cục trang | Đang dùng |
| [welcomyou/gmft-tatr-onnx](https://huggingface.co/welcomyou/gmft-tatr-onnx) | Phát hiện bảng và nhận dạng cấu trúc bảng | Đang dùng |
| [welcomyou/docling-tableformer-v1-onnx-stepcache](https://huggingface.co/welcomyou/docling-tableformer-v1-onnx-stepcache) | Phân tích cấu trúc bảng | Đang dùng |
| [welcomyou/scanindex-models](https://huggingface.co/welcomyou/scanindex-models) | Xác định hướng chữ bằng PaddleOCR | Đang dùng |
| [welcomyou/e5-small-vn-archive-mix50](https://huggingface.co/welcomyou/e5-small-vn-archive-mix50) | Tìm kiếm theo ngữ nghĩa | Tạm ngưng |
| `BAAI/bge-reranker-v2-m3` (mô hình gốc) | Xếp hạng lại kết quả tìm kiếm | Tạm ngưng |

ScanIndex hiện dùng Tantivy và SQLite để tìm kiếm. Các mô hình tạm ngưng không được tải tự động. Xem [mã huấn luyện mô hình tìm kiếm](train-convert/archive-embedder/).

### Tải mô hình lên Hugging Face sau khi huấn luyện

```powershell
huggingface-cli login
python scripts\upload_models_to_hf.py            # tất cả
python scripts\upload_models_to_hf.py --only welcomyou/layoutlmv3-vn-admin-kie   # một kho
python scripts\upload_models_to_hf.py --dry-run  # xem trước
```

## Cấu hình

Cấu hình người dùng nằm trong `settings-<version>.ini` (ví dụ
`settings-1.1.29.ini`) tại thư mục dữ liệu. Khi nâng cấp, ứng dụng có thể
kế thừa cấu hình từ phiên bản trước, kể cả tệp cũ `settings.ini`.
Tệp `settings.ini.example` ở thư mục gốc là mẫu cấu hình.

## Thư viện chính

PySide6 · PyMuPDF · pikepdf · CTranslate2 · Transformers · ONNX Runtime ·
DocLayout-YOLO · GMFT · OpenCV · LightGBM · tantivy · pyHanko · pywin32

## Giấy phép

Mã nguồn ScanIndex hiện chưa được cấp giấy phép nguồn mở hoặc giấy phép thương mại.
Dự án được phát triển phục vụ nhu cầu sử dụng **nội bộ, không thương mại**.

Xem giấy phép từng mô hình tại [welcomyou/scanindex-models](https://huggingface.co/welcomyou/scanindex-models#licenses) và các kho mô hình nêu trên. Một số mô hình gốc có thể hạn chế việc sử dụng thương mại.

[Chrome ScreenAI](#bản-quyền-chrome-screenai) thuộc Google LLC hoặc chủ sở hữu tương ứng. Tài liệu này không cấp quyền phân phối, cấp phép lại, thương mại hóa hoặc sử dụng ScreenAI ngoài phạm vi nội bộ, phi thương mại.
