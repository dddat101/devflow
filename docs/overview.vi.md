# Tài Liệu Tổng Hợp `devflow`: Từ Nền Tảng SDLC Đến Quy Trình Phát Triển Phần Mềm Có Hỗ Trợ AI

> **Ngôn ngữ:** [English (canonical)](overview.md) | Tiếng Việt
>
> **Đối tượng đọc:** Quản lý kỹ thuật / stakeholder, kỹ sư phần mềm / firmware, và các nhóm áp dụng AI coding agent vào quy trình phát triển.

---

## Tóm Tắt Dành Cho Quản Lý & Kỹ Sư (Executive Summary)

Các dự án phần mềm và hệ thống nhúng hiện đại hiếm khi thất bại vì lập trình viên gõ code chậm; chúng thường gặp sự cố ở các **điểm tiếp giáp giữa ý định, thực thi, kiểm chứng và bằng chứng nghiệm thu**. Khi AI coding agent giúp tạo code nhanh gấp nhiều lần trên các workspace đa repository, những điểm tiếp giáp này càng dễ rạn nứt: AI có thể sửa hàng loạt file trong vài giây, nhưng vẫn có thể bỏ qua bước phân tích bài toán, chạy lệnh git phá hủy, báo "đã pass" dựa trên kết quả test cũ (`stale`), hoặc bỏ qua bước phê duyệt của con người.

`devflow` là bộ công cụ CLI độc lập, có tính tất định (deterministic) và trung lập nền tảng (vendor-neutral), đóng vai trò **trục thực thi và quản trị bằng chứng** xuyên suốt 5 giai đoạn của vòng đời phát triển phần mềm (`analyze -> plan -> develop -> test -> report`). Thay vì nhúng logic LLM vào công cụ build/test, `devflow` cung cấp một hợp đồng máy-đọc-được chặt chẽ (`--json`, `schema_version: 1`, mã thoát có ngữ nghĩa `0..4`) để cả kỹ sư và AI coding agent bên ngoài cùng vận hành an toàn.

Khi kết hợp với bộ skill quy trình tư duy như **superpowers** (brainstorming, lập kế hoạch, TDD, debug hệ thống, review code và kỷ luật xác thực), hai bên tạo thành vòng khép kín hoàn chỉnh: **superpowers** quản trị *cách tư duy và làm việc*, còn **devflow** quản trị *cách thực thi, kiểm thử, khóa cổng phê duyệt và kiểm toán bằng chứng*.

| Mối quan tâm của tổ chức | Rủi ro truyền thống | Rủi ro khuếch đại trong thời đại AI | Cách `devflow` giải quyết |
| :--- | :--- | :--- | :--- |
| **Tính ổn định khi triển khai** | Script tự viết dễ gãy giữa các máy và repo | AI tự chế các lệnh shell mong manh, khó tái lập | Cấu hình 5 lớp thống nhất (`devflow.yaml` + `devflow.local.yaml`) và chế độ xem trước `--dry-run` |
| **Chất lượng & an toàn phát hành** | Gắn nhầm log test cũ cho bản build mới | AI "ảo giác đã xong" sau khi sửa thêm code mà không test lại | Cơ chế tự động đánh dấu `STALE` khi có build/deploy mới + phát hiện git drift |
| **Quản trị & tuân thủ (Governance)** | Phê duyệt miệng, thiếu hồ sơ bằng chứng | AI tự vượt qua khâu duyệt hoặc ghi đè lịch sử git | Cổng phê duyệt bắt buộc (exit code `3`), chặn lệnh git phá hủy, audit trail cho `--force --reason` |
| **Khả năng quan sát & đo lường** | Khó đo lượng việc phải làm lại (rework) | Không phân biệt được thao tác do người hay AI thực hiện | Nhật ký append-only `events.jsonl` (`actor`, `duration_ms`, `exit_code`) + `devflow metrics` |

---

## 1. Vòng Đời Phát Triển Phần Mềm (SDLC) Cơ Bản

Về bản chất, mọi thay đổi kỹ thuật đáng tin cậy -- dù là dịch vụ Python, giao diện web hay firmware thiết bị mạng -- đều đi qua 5 giai đoạn liên kết chặt chẽ theo quan hệ nhân–quả:

```mermaid
flowchart LR
    A["1. Analyze (Phân tích & Tiêu chí)"] --> B["2. Plan (Thiết kế & Chiến lược test)"]
    B --> C["3. Develop (Code, Build & Triage)"]
    C --> D["4. Test (Deploy & Kiểm thử đa suite)"]
    D --> E["5. Report (Báo cáo nghiệm thu truy vết)"]
    D -. "Lỗi / Hồi quy" .-> C
    E -. "Từ chối / Đổi phạm vi" .-> A
```

1. **Phân tích (`analyze`):** Làm rõ bài toán, phạm vi, ràng buộc và tiêu chí nghiệm thu khách quan. *Ý nghĩa:* yêu cầu mơ hồ chắc chắn dẫn đến lãng phí công sức ở mọi bước phía sau.
2. **Lập kế hoạch (`plan`):** Chuyển yêu cầu thành thiết kế kiến trúc, giao diện giữa các module, phương án xử lý rủi ro và kế hoạch kiểm thử cụ thể. *Ý nghĩa:* phát hiện sai sót thiết kế trên giấy luôn rẻ hơn nhiều lần so với sửa lỗi sau khi đã nạp lên phần cứng.
3. **Phát triển (`develop`):** Triển khai mã nguồn, quản lý version control sạch sẽ, biên dịch/build sản phẩm và phân loại lỗi biên dịch (`triage`). *Ý nghĩa:* build tái lập được và triage có cấu trúc giúp vòng lặp sửa lỗi nhanh và rõ nguyên nhân.
4. **Kiểm thử (`test`):** Triển khai hoặc nạp bản build mới lên môi trường đích / thiết bị thật (DUT) và chạy các bộ kiểm thử tự động (unit, network-lab, REST API, frontend). *Ý nghĩa:* chứng minh hành vi thực tế của đúng bản build sẽ phát hành.
5. **Báo cáo nghiệm thu (`report`):** Tổng hợp yêu cầu, lịch sử phê duyệt, bằng chứng build/deploy/verify và kiểm tra sai lệch mã nguồn (drift) thành hồ sơ nghiệm thu có thể kiểm chứng. *Ý nghĩa:* cung cấp căn cứ khách quan cho quyết định phát hành thay vì xác nhận cảm tính.

### Bài Toán Phương Pháp Luận: Chặt Chẽ vs. Tốc Độ

Các phương pháp SDLC truyền thống thường đặt đội ngũ vào thế đánh đổi:
- **Stage-Gate / V-Model thuần túy** đảm bảo tính truy vết và tuân thủ cao (đặc biệt trong lĩnh vực nhúng/viễn thông), nhưng trở nên nặng nề nếu mọi vòng lặp build-test nhỏ đều bị chặn bởi thủ tục phê duyệt.
- **Lặp tự do không kiểm soát** cho cảm giác nhanh lúc đầu, nhưng nhanh chóng mất dấu kiểm thử, lẫn lộn log cũ/mới và rủi ro cao khi bàn giao.

`devflow` kết hợp có chủ đích cả hai phương pháp luận:
- **Iterative CI/Verification ở vòng lặp phát triển hàng ngày:** Các lệnh thực thi (`status`, `git`, `build`, `deploy`, `verify`, `pipeline`) luôn **không bị chặn (non-blocking)** để kỹ sư lặp nhanh *sửa code -> build -> nạp thiết bị -> chạy test*.
- **Stage-Gate / V-Model ở lớp nghiệm thu chính thức:** Các cổng phê duyệt (`require_approval`), cơ chế mất hiệu lực `STALE` và kiểm tra cổng khi `report generate` đảm bảo không có bản phát hành nào thiếu bằng chứng hợp lệ.

---

## 2. Nút Thắt Thực Tế Của Lập Trình Viên Trong Kỷ Nguyên AI

### 2.1 Các Vấn Đề Kinh Điển Trong Môi Trường Đa Repo & Hệ Thống Thực

Trong các hệ thống thực tế gồm nhiều repository liên kết (firmware, giao diện web, lab mạng, bộ test REST API độc lập), lập trình viên thường xuyên đối mặt với các nút thắt vận hành:

- **Phân mảnh chuỗi công cụ:** Mã nguồn nằm ở một repo, quá trình biên dịch chạy qua SSH trên build server từ xa, nạp thiết bị cần Linux network namespace (`netns`) với quyền `root`, còn kiểm thử lại rải rác ở nhiều virtualenv `pytest` và toolchain Node/Vite khác nhau.
- **Bẫy hệ thống tệp chia sẻ (SMB/CIFS/NFS):** Chạy trực tiếp `git` hoặc công cụ build cục bộ trên thư mục mã nguồn gắn qua SMB gây chậm re-index, nhiễu quyền thực thi `100755` và lỗi symlink.
- **Xung đột quyền `root` vs `non-root`:** Chạy cả quy trình bằng `sudo` làm mất quyền đọc SSH key cá nhân, sai lệch cấu hình git và tạo ra các file/thư mục thuộc sở hữu `root`.
- **Thao tác thủ công không để lại dấu vết:** Chạy lệnh rời rạc trong terminal và copy-paste kết quả vào ticket khiến việc đối chiếu commit nào tương ứng với kết quả test nào trở nên rất khó khăn.

### 2.2 Những Rủi Ro Mới Khi Làm Việc Với AI Coding Agent

AI coding agent làm giảm mạnh thời gian viết code, khiến nút thắt dịch chuyển từ *tốc độ gõ code* sang *khả năng kiểm soát, xác thực và tin cậy*. Nếu thiếu hành lang thực thi tất định, 5 kiểu lỗi mới xuất hiện rất phổ biến:

1. **Nhảy cóc bỏ qua phân tích:** Agent có xu hướng sửa file ngay khi nhận yêu cầu, bỏ qua làm rõ phạm vi, ràng buộc kiến trúc và tiêu chí test.
2. **"Ảo giác đã hoàn thành" và bằng chứng quá hạn (`stale`):** Agent chạy test pass, sau đó sửa thêm "một dòng nhỏ" rồi tuyên bố đã xong — trong khi kết quả pass thuộc về bản build/commit trước đó.
3. **Thao tác phá hủy ngoài ý muốn:** Khi gặp conflict hoặc working tree bẩn, agent có thể chạy `git reset --hard`, `git clean -fd`, `git commit --amend` hoặc `git push --force`, làm mất công sức chưa sao lưu.
4. **Đầu ra CLI khó phân tích và dễ treo luồng tự động:** Lệnh hỏi mật khẩu tương tác (`ssh`, `sudo`), mã màu ANSI lẫn vào `stdout` và mã lỗi thiếu nhất quán khiến agent bị treo hoặc hiểu nhầm lỗi thành thành công.
5. **Mù thông tin kiểm toán (Audit Blindness):** Quản lý kỹ thuật không biết lệnh nào do người chạy hay AI chạy, mất bao nhiêu lần retry mới build/test pass, cổng duyệt có bị bỏ qua hay không, và code có bị sửa thêm sau lần test pass cuối cùng hay không.

---

## 3. Cách `devflow` Giải Quyết Từng Vấn Đề

### 3.1 Bảng Ánh Xạ Nhân–Quả (Vấn Đề -> Hệ Quả -> Cơ Chế `devflow`)

| Vấn đề (Nguyên nhân) | Rủi ro vận hành (Hệ quả) | Cơ chế giải quyết của `devflow` |
| :--- | :--- | :--- |
| Lệnh build, nạp thiết bị, chạy test rời rạc ở nhiều repo | Script chắp vá, khó onboarding, chạy không đồng nhất | Một CLI duy nhất điều phối các adapter `source`, `build`, `deploy`, `verify` (đa suite) và `report` qua `devflow.yaml` |
| Mount SMB/CIFS chậm và nhiễu git status | Sai diff quyền file, build/lint cục bộ lỗi | Hỗ trợ `prefer_remote: true` trên `devflow git` và build/verify qua SSH không tương tác |
| Xung đột quyền `root` và user thường | Hỏng truy cập `~/.ssh`, artifact thuộc quyền `root` | Chạy hoàn toàn ở quyền non-root; chỉ nâng quyền cục bộ qua `SudoRunner` (`sudo -n`) cho các lệnh cần `--netns` |
| Prompt nhập mật khẩu làm treo luồng tự động | Treo CI hoặc vòng lặp AI agent | SSH luôn bật `-o BatchMode=yes`, `sudo -n` fail-fast và ánh xạ rõ ra mã lỗi `4` / `2` |
| Nguy cơ chạy nhầm lệnh git phá hủy | Mất commit hoặc ghi đè thay đổi chưa lưu | Bộ chặn destructive git mặc định (exit code `2`), chỉ cho phép khi người dùng chỉ định `--allow-destructive` |
| Dùng kết quả test cũ cho bản code mới | Báo cáo nghiệm thu "đạt ảo", lọt lỗi hồi quy | Tự động đánh dấu `STALE` cho giai đoạn sau khi có `build`/`deploy` mới hoặc `stage reject`, kết hợp phát hiện git drift |
| Agent bỏ qua bước duyệt của con người | Thiếu kiểm soát thiết kế hoặc nghiệm thu sớm | Cổng `require_approval` trả về `GateBlockedError` (exit code `3`); mọi `--force` bắt buộc kèm `--reason` và hiện cảnh báo nổi bật trong báo cáo |
| Output terminal khó parse đối với AI | Agent đọc nhầm trạng thái pass/fail | Chế độ `--json` xuất đúng 1 đối tượng JSON `schema_version: 1` trên `stdout`, hỗ trợ `devflow schema --json` và mã thoát ngữ nghĩa `0..4`, `130` |
| Thiếu dữ liệu đo hiệu quả người vs. AI | Không đánh giá được rework và điểm nghẽn | Nhật ký append-only `events.jsonl` (`--actor` / `DEVFLOW_ACTOR`, `duration_ms`, `git_head`, `git_dirty`) tổng hợp qua `devflow metrics` |

### 3.2 Mô Hình Vận Hành Kép & Máy Trạng Thái `STALE`

`devflow` tách bạch rõ **thực thi thường nhật** và **cổng nghiệm thu chính thức**:

- **Thực thi độc lập:** `devflow status`, `git`, `build`, `deploy` (`upgrade`), `verify` và `pipeline` có thể chạy bất cứ lúc nào. Khi có work-item run đang mở (hoặc truyền `--run <id>`) và không bật `--dry-run`, toàn bộ bằng chứng JSON được lưu tự động vào `.devflow/runs/<run_id>/evidence/`.
- **Cổng phê duyệt và tự động hủy hiệu lực (`STALE`):** Khi có bước bị reject hoặc có bản `build`/`deploy` mới hơn sau khi `test` đã pass, các giai đoạn phía sau tự động chuyển sang `stale` để đảm bảo `report generate` không thể âm thầm xuất báo cáo đạt trên bằng chứng cũ.

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> in_progress : stage start / cập nhật tài liệu
    in_progress --> awaiting_approval : stage submit (cần duyệt)
    in_progress --> passed : stage submit (không cần duyệt) / chạy đạt
    in_progress --> failed : build hoặc verify lỗi
    failed --> passed : sửa lỗi và chạy lại đạt
    awaiting_approval --> approved : stage approve --by reviewer
    awaiting_approval --> in_progress : stage reject --reason
    approved --> stale : giai đoạn trước bị reject
    passed --> stale : có build/deploy mới hoặc bị reject trước đó
    stale --> passed : chạy lại verify và đạt
    stale --> approved : submit và duyệt lại
```

### 3.3 Bốn Trụ Cột Kiến Trúc (Tại Sao `devflow` Mở Rộng Sạch Mà Không Thành Script Chắp Vá)

Chi tiết kỹ thuật nằm tại [Architecture](architecture.md) và [Hexagonal Architecture Guide](hexagonal-architecture-guide.md). Bốn trụ cột cốt lõi gồm:

1. **Kiến trúc Hexagonal (Ports & Adapters):** Phụ thuộc một chiều tuyệt đối vào bên trong (`cli/presentation -> application -> ports + adapters -> domain <- config & infra`). Mô hình miền là các dataclass bất biến (`@dataclass(frozen=True)`), đồng thời hỗ trợ mở rộng adapter bên thứ ba qua Python entry points (`devflow.source`, `devflow.build`, `devflow.deploy`, `devflow.verify`, `devflow.report`).
2. **Tích hợp đa repo theo hợp đồng (Contract-First):** `devflow` không bao giờ import trực tiếp module Python của các repo anh em như `netlab` hay bộ test API. Mọi giao tiếp đi qua CLI subprocess và JSON `schema_version: 1`, giúp từng repo phát triển và kiểm thử độc lập.
3. **Cấu hình 5 lớp và tách bạch thông tin nhạy cảm:** Hợp nhất cấu hình theo thứ tự ưu tiên rõ ràng -- `mặc định < devflow.yaml (lưu git, dùng chung) < devflow.local.yaml (gitignore, cấu hình máy cục bộ) < biến môi trường DEVFLOW_* < cờ CLI` -- và fail-fast ngay khi có key sai (exit code `2`).
4. **Lưu trữ nguyên tử và dừng an toàn:** Mọi file trạng thái, bằng chứng và báo cáo đều ghi qua cơ chế `file tạm -> flush -> fsync -> os.replace()`, tránh hỏng JSON khi sự cố hoặc nhấn `Ctrl+C` (exit code `130`).

### 3.4 Vai Trò Của `devflow` CLI vs. `devflow` Skill (`SKILL.md`)

`devflow` phục vụ trực tiếp cho lập trình viên, đồng thời đi kèm skill chuẩn cho AI agent ([SKILL.md](../skills/devflow/SKILL.md)):

| Khía cạnh | `devflow` CLI (Ràng buộc cơ học) | `devflow` Skill (`SKILL.md`, Giao thức hành vi) |
| :--- | :--- | :--- |
| **Vai trò** | Thực thi lệnh, quản lý state-machine, lưu bằng chứng và trả mã thoát | Hướng dẫn AI agent *cách* và *thời điểm* gọi `devflow` an toàn |
| **Khám phá tính năng** | Cung cấp lệnh `devflow schema --json` | Yêu cầu agent kiểm tra schema trước khi vận hành |
| **Định dạng & kiểm toán** | Xuất đúng 1 JSON trên `stdout`; ghi nhận `actor` vào `events.jsonl` | Bắt buộc truyền `--json` và đặt `DEVFLOW_ACTOR=agent` |
| **An toàn vận hành** | Chặn destructive git (exit `2`), chặn report thiếu duyệt (exit `3`), hỗ trợ `--dry-run` | Yêu cầu chạy `--dry-run` khi trạng thái môi trường chưa chắc chắn; cấm tự dùng `--force` |
| **Xử lý lỗi** | Phân loại lỗi có cấu trúc (`execution`, `config`, `privilege`, `gate_blocked`, `connectivity`) | Ánh xạ từng mã thoát `0..4` thành hành động cụ thể (chẩn đoán, sửa config, dừng chờ người duyệt, báo lỗi mạng) |

---

## 4. Kết Hợp `devflow` Với `superpowers`: Khép Kín Vòng Tư Duy & Thực Thi

### 4.1 Phân Tách Trực Giao: Process (Quy Trình Tư Duy) vs. Execution (Thực Thi & Quản Trị)

`devflow` cố tình **không** quy định cách kỹ sư hay AI suy luận kiến trúc, viết unit test hay tìm nguyên nhân gốc (root cause). Ngược lại, bộ **superpowers** (tập hợp các skill về kỷ luật kỹ thuật như brainstorming, lập kế hoạch, TDD, debug hệ thống, code review và xác thực trước khi báo xong) đảm bảo chất lượng tư duy, nhưng tự nó không biết cách SSH build firmware, flash DUT qua `netlab`, chạy đa suite kiểm thử hay khóa cổng nghiệm thu bằng state-machine.

Khi kết hợp, hai hệ thống khớp nhau theo ranh giới **Process vs. Execution**:

```mermaid
flowchart TD
    subgraph SP["superpowers (Kỷ luật tư duy & quy trình)"]
        S1["brainstorming & writing-plans"]
        S2["TDD / executing-plans / systematic-debugging"]
        S3["requesting-code-review & verification-before-completion"]
        S4["finishing-a-development-branch"]
    end

    subgraph DF["devflow (Thực thi tất định & quản trị bằng chứng)"]
        D1["run create / stage submit / approve (Cổng Exit 3)"]
        D2["devflow git / build --triage (Bằng chứng Develop)"]
        D3["devflow deploy / verify --all-suites (Bằng chứng Test + STALE)"]
        D4["devflow report generate / metrics (Nghiệm thu & Kiểm toán)"]
    end

    S1 -- "Tạo spec & kế hoạch chặt chẽ" --> D1
    S2 -- "Điều khiển vòng code & build an toàn" --> D2
    S3 -- "Yêu cầu bằng chứng mới khách quan" --> D3
    S4 -- "Xác nhận nhánh sạch để tích hợp" --> D4
```

### 4.2 Ma Trận Phối Hợp Theo Từng Giai Đoạn SDLC

| Giai đoạn SDLC | Vai trò của `superpowers` (Cách tư duy & làm việc) | Vai trò của `devflow` (Cách thực thi & chứng minh) |
| :--- | :--- | :--- |
| **1. Analyze** | `brainstorming`: làm rõ bài toán, ràng buộc, edge cases và non-goals trước khi đụng code | Khởi tạo work-item run, lưu dấu tài liệu yêu cầu, khóa cổng chờ người duyệt (`exit 3`) |
| **2. Plan** | `writing-plans`: chia nhỏ công việc thành các bước có thể kiểm chứng, giao diện và test case rõ ràng | Ghi nhận bước phê duyệt kế hoạch (`stage submit/approve plan`) trước nghiệm thu |
| **3. Develop** | `test-driven-development`, `executing-plans` / `subagent-driven-development`, `systematic-debugging`: viết code sạch và sửa lỗi từ nguyên nhân gốc | Chạy `devflow git` (an toàn trên remote, chặn lệnh phá hủy) và `devflow build --triage`, tự lưu bằng chứng build |
| **4. Test** | `requesting-code-review`, `verification-before-completion`: không chấp nhận tuyên bố "đã xong" khi thiếu bằng chứng mới | Chạy `devflow deploy` (nạp DUT) và `devflow verify` (`netlab`, `api`, `frontend`), tự đánh dấu `stale` nếu có thay đổi sau test |
| **5. Report** | `finishing-a-development-branch`: kiểm tra trạng thái nhánh sạch trước khi tích hợp | Sinh `05_acceptance_report.{md,json}`, kiểm tra git drift và tổng hợp `devflow metrics` |

### 4.3 So Sánh Hiệu Quả (`1 + 1 > 2`)

| Cách áp dụng | Điểm mạnh đạt được | Khoảng trống còn lại |
| :--- | :--- | :--- |
| **Chỉ dùng `devflow`** | Build/flash/test an toàn, có cổng phê duyệt, chống `stale`, có audit log | Agent vẫn có thể nhảy vào sửa code khi thiết kế còn yếu, bỏ qua TDD hoặc sửa lỗi theo kiểu thử-sai |
| **Chỉ dùng `superpowers`** | Phân tích kỹ, thiết kế rõ, debug theo nguyên nhân gốc, kỷ luật kiểm chứng cao | Thiếu hạ tầng thực thi chuẩn cho đa repo SSH/netns, thiếu cơ chế `STALE` tự động, thiếu `events.jsonl` và báo cáo nghiệm thu chuẩn |
| **Kết hợp `devflow` + `superpowers`** | Chất lượng tư duy và kỹ thuật cao đi kèm thực thi tất định đa repo, cổng phê duyệt rõ ràng và bằng chứng tự động | Chỉ cần giữ 3 nguyên tắc phối hợp đơn giản bên dưới để tránh trùng lặp |

### 4.4 Nguyên Tắc Phối Hợp Tránh Xung Đột & Trùng Lặp

1. **Một nguồn sự thật cho spec và plan:** Chỉ mở full 5-stage `devflow run` khi cần theo dõi nghiệm thu hoặc xuất báo cáo cho ticket. Khi dùng song song, để `.devflow/runs/<id>/01_requirements.md` và `02_plan.md` tham chiếu tới tài liệu spec/plan đã duyệt của `superpowers` thay vì duy trì hai bản giống nhau.
2. **Tôn trọng đặc thù hệ thống tệp khi dùng git worktree:** Chỉ dùng `using-git-worktrees` của `superpowers` cho các repo Linux cục bộ. Với các repo mount qua SMB/CIFS (như firmware hoặc frontend từ xa), mọi thao tác git phải đi qua `devflow git --json -- ...`.
3. **Tách lớp tổng hợp bằng chứng và lớp trình bày QA sign-off:** Dùng `devflow report generate --json` để tổng hợp bằng chứng chuẩn xác và kiểm tra drift; nếu tổ chức cần biểu mẫu QA sign-off riêng cho ticket, hãy lấy số liệu trực tiếp từ bằng chứng của `devflow` thay vì gõ lại thủ công.

---

## 5. Minh Họa Thực Chiến End-to-End: Từ Ý Tưởng Đến Báo Cáo Nghiệm Thu

Xét một work-item đa repo điển hình `WI-2026-042`: **bổ sung tính năng cấu hình remote syslog**, đi qua đồng thời repo firmware, giao diện web frontend, lab mạng (`netlab`) và bộ kiểm thử REST API độc lập (`api-validator`).

```mermaid
sequenceDiagram
    actor Human as Kỹ sư / Reviewer
    participant AI as AI Agent (superpowers + devflow skill)
    participant DF as devflow CLI
    participant Env as Build Host / DUT / Test Suites

    Human->>AI: Giao yêu cầu WI-2026-042
    AI->>Human: Brainstorm phạm vi & lập spec/plan (superpowers)
    AI->>DF: devflow run create ... && stage submit analyze & plan --json
    DF-->>AI: awaiting_approval (cổng report = exit 3)
    Human->>DF: devflow stage approve analyze & plan --by tech-lead
    AI->>DF: devflow git --json -- status -s
    AI->>DF: devflow build --env dev --triage --json
    DF->>Env: Remote SSH build + kiểm tra artifact
    Env-->>DF: Build OK + evidence/build_*.json
    AI->>DF: devflow deploy --netns ns-pc --json
    DF->>Env: netlab dut upgrade (chuyển bank + kiểm tra reboot)
    AI->>DF: devflow verify --all-suites --json
    DF->>Env: Chạy các suite netlab + api + frontend
    Env-->>DF: API test fail (exit 1)
    AI->>AI: Tìm nguyên nhân gốc & sửa lỗi (systematic-debugging + TDD)
    AI->>DF: devflow build --json (đánh dấu test & report thành STALE)
    AI->>DF: devflow deploy && devflow verify --all-suites --json
    Env-->>DF: Tất cả suite pass (exit 0)
    AI->>DF: devflow report generate --json && devflow metrics --json
    DF-->>Human: 05_acceptance_report.md/.json + tổng hợp drift/metrics
```

### Bốn Điểm Nhấn Quan Trọng Trong Luồng Trên

1. **Bảo vệ cổng phê duyệt của con người (Exit Code `3`):** Dù agent có gọi nhầm `devflow report generate --json` khi `analyze` hoặc `plan` chưa được duyệt, `devflow` chặn lại ngay bằng exit code `3` (`gate_blocked`) và agent phải dừng chờ reviewer xác nhận.
2. **Xử lý lỗi thực tế có bằng chứng (Exit Code `1`):** Khi bộ test API thất bại, `devflow` tự lưu JUnit XML, báo cáo HTML và file bắt gói tin (PCAP) vào `.devflow/runs/WI-2026-042/evidence/`. Agent dựa vào đó chạy `systematic-debugging` để sửa đúng gốc rễ.
3. **Chặn triệt để báo cáo "đạt ảo" (`STALE`):** Ngay khi chạy lại `devflow build` để sửa lỗi, mọi kết quả `test` và `report` trước đó tự động chuyển sang `stale`. Không thể tạo báo cáo đạt cho đến khi bản build mới được nạp lại và `verify` chạy pass toàn bộ.
4. **Đóng gói nghiệm thu minh bạch:** `devflow report generate` xuất `05_acceptance_report.md` và `05_acceptance_report.json` ghi rõ mã commit, danh sách phê duyệt, kết quả từng suite và trạng thái drift (`drifted: false`).

---

## 6. Hướng Dẫn Áp Dụng, Anti-Patterns & Đo Lường Hiệu Quả

### 6.1 Chọn Đúng Chế Độ Làm Việc

| Tình huống | Chế độ khuyến nghị | Lệnh tiêu biểu |
| :--- | :--- | :--- |
| Kiểm tra nhanh môi trường, build thử, hoặc probe DUT | **Chế độ công cụ độc lập (Independent Toolkit)** | `devflow status`, `devflow build --triage`, `devflow verify --probe` |
| Lặp nhanh hàng ngày trên nhiều repo (sửa -> build -> nạp -> test đích) | **Chế độ Pipeline độc lập** | `devflow pipeline --suite api --scenario tests/api/service/` |
| Phát triển tính năng, release candidate, sửa lỗi cần QA sign-off hoặc giao cho AI thực hiện | **Quy trình 5 giai đoạn đầy đủ** (`devflow` + `superpowers`) | `run create` -> `stage submit/approve` -> `pipeline --all-suites` -> `report generate` -> `metrics` |

### 6.2 Năm Anti-Patterns Cần Tránh

1. **Dùng `--force` như thói quen tắt đường:** Vượt cổng thường xuyên làm mất ý nghĩa kiểm soát chất lượng và để lại cảnh báo vĩnh viễn trong `05_acceptance_report.md`. Chỉ dùng `--force --reason "..."` trong tình huống khẩn cấp có người chịu trách nhiệm phê duyệt.
2. **Bỏ qua `devflow git` trên thư mục mount SMB/CIFS:** Chạy `git` cục bộ trên repo SMB gây chậm và sinh nhiễu `100755`. Luôn dùng `devflow git --json -- ...` (hoặc `--repo <name>`).
3. **Chạy `devflow` bằng `root`:** Làm hỏng đường dẫn SSH key của user và tạo file `.devflow/` thuộc quyền `root`. Luôn chạy bằng user thường và cấu hình `NOPASSWD` theo phạm vi hẹp cho `use_sudo: "auto"`.
4. **Commit cấu hình máy cá nhân vào `devflow.yaml`:** Ghi cứng IP host SSH, đường dẫn local hay credential vào file được track sẽ phá vỡ tính dùng chung và rò rỉ thông tin môi trường. Luôn đặt chúng trong `devflow.local.yaml` (đã gitignore).
5. **Bỏ qua cảnh báo git drift trước khi bàn giao:** Nếu `devflow run show` hoặc `devflow metrics` báo `drifted: true` (HEAD đã dịch chuyển hoặc working tree còn thay đổi chưa commit sau lần `verify` pass cuối), cần commit sạch và chạy kiểm thử lại trước khi đóng ticket.

### 6.3 Đo Lường Hiệu Quả Kỹ Thuật & AI (`devflow metrics`)

Mọi lệnh không chạy `--dry-run` đều được ghi bổ sung vào `.devflow/events.jsonl`. Lệnh `devflow metrics [run_id] [--all] --json` chuyển hóa lịch sử thực thi thành các chỉ số thực tế cho cả đội ngũ kỹ thuật và quản lý:

| Nhóm chỉ số | Trường dữ liệu chính | Giá trị phân tích |
| :--- | :--- | :--- |
| **Chất lượng thực thi** | `first_pass`, `attempts_to_first_pass`, `retries` (theo `build` / `deploy` / `verify`) | Đánh giá xem việc làm kỹ spec, TDD và pre-check có giúp giảm số lần build/test lại hay không |
| **Thời gian chu kỳ** | `avg_duration_ms`, `span_seconds` theo từng giai đoạn | Xác định khâu nào tốn thời gian nhất (build, nạp thiết bị, chạy test hay chờ duyệt) |
| **Phối hợp Người & AI** | `actor_counts` (`human` vs. `agent` qua `DEVFLOW_ACTOR`) | Đo mức độ ủy quyền an toàn cho AI qua từng work-item |
| **Sức khỏe quản trị** | `gate_blocks`, `rejections`, `force_events`, `stale_transitions` | Theo dõi tần suất cổng chặn lỗi sớm, tỉ lệ reject kế hoạch và phát hiện lạm dụng `--force` |
| **Độ tin cậy phát hành** | `drift.drifted`, `last_verify_git_head`, `current_git_dirty` | Xác nhận sản phẩm đã kiểm thử còn khớp nguyên vẹn với trạng thái mã nguồn hiện tại hay không |

---

## 7. Tài Liệu Tham Khảo Liên Quan

- [Architecture](architecture.md) -- Kiến trúc phân lớp Hexagonal, state-machine 5 giai đoạn, hợp đồng JSON với `netlab` và hệ thống plugin.
- [Hexagonal Architecture Guide](hexagonal-architecture-guide.md) -- Phân tích chuyên sâu thiết kế Ports-and-Adapters trong `devflow`.
- [Setup and Usage Guide](setup-and-usage.md) -- Hướng dẫn cài đặt, cấu hình `sudo`/`SSH`, preset đa repo và xử lý sự cố.
- [Configuration Reference](configuration.md) -- Thứ tự ưu tiên 5 lớp, `devflow.local.yaml`, biến môi trường `DEVFLOW_*` và tùy chọn từng adapter.
- [AI Agent Usage Guide](ai-agent-usage.md) -- Hợp đồng `--json` (`schema_version: 1`), mã thoát và cổng phê duyệt Human-in-the-Loop.
- [Companion Agent Skill](../skills/devflow/SKILL.md) -- File `SKILL.md` sẵn sàng tích hợp cho các AI coding agent điều khiển `devflow`.
