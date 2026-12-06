import argparse
import os
import stat
import csv
import logging
import logging.handlers
import sqlite3
import sys
import time
import uuid
import re
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime, timedelta

# ============================================================
# تنظیمات اصلی
# ============================================================
# نکته: SOURCE_DIR ، DEST_DIR و REPORT_DIR دیگر اینجا هاردکد نشده‌اند؛
# این سه مسیر همان ابتدای اجرای برنامه از خود کاربر با input() پرسیده
# می‌شوند (تابع get_user_paths پایین‌تر در همین فایل، و بخش
# «if __name__ == "__main__"» در انتهای فایل).
SOURCE_DIR: Path   # پوشه مبدا -- از کاربر گرفته می‌شود
DEST_DIR: Path     # پوشه مقصد -- از کاربر گرفته می‌شود
REPORT_DIR: Path   # پوشه گزارش‌ها -- از کاربر گرفته می‌شود

# Preview one pass by default. Destructive moves require --execute.
RUN_CONTINUOUSLY = False
SCAN_INTERVAL_SECONDS = 300      # فاصله بین هر دور اسکن در حالت شبانه‌روزی (ثانیه) -- فقط وقتی RUN_CONTINUOUSLY=True

STABLE_FILE_MIN_AGE_SECONDS = 15  # اگر فایلی کمتر از این مدت از آخرین تغییرش گذشته باشد،
                                   # هنوز در حال نوشتن فرض می‌شود و این دور رد می‌شود
                                   # (در دور بعدی دوباره بررسی می‌شود)

FILE_EXTENSIONS = [".pdf", ".tif", ".tiff", ".jpg", ".jpeg", ".png"]   # پسوندهای مورد قبول (بدون حساسیت به حروف بزرگ/کوچک)
CSV_ROTATE_LIMIT = 50_000     # چرخش فایل CSV پس از هر ۵۰,۰۰۰ رکورد
PROGRESS_EVERY = 500          # نمایش پیشرفت در کنسول هر N فایل

REPORT_RETRY_ATTEMPTS = 3        # تعداد تلاش برای ثبت گزارش/ازسرگیری/انتقال در صورت خطای موقتی
REPORT_RETRY_DELAY_SECONDS = 2   # مکث بین هر تلاش (ثانیه)

# استخراج شماره مدرک تکیه‌اش روی خودِ ساختار مسیره، نه یک فهرست ثابت
# (چون تعداد شماره‌های واقعی میلیون‌ها تاست، نه چند مورد مشخص). دنبال این
# پوشه‌ها می‌گردیم؛ عدد داخل نام پوشه‌ی بلافاصله بعدشان، به‌عنوان شماره
# مدرک در نظر گرفته می‌شود (بدون حساسیت به حروف بزرگ/کوچک).
DOCUMENT_NUMBER_ANCHORS = ("order", "fileserialnumber")

# کلمات کلیدی دسته‌بندی نوع مدرک؛ در کل مسیر (پوشه‌ها یا نام فایل) دنبالشان
# می‌گردیم، بدون حساسیت به حروف بزرگ/کوچک.
# ترتیب دقیقاً بر اساس سند Word که فرستادی؛ کد هر دسته، رتبه‌اش در همین
# لیست است (۱ تا ۱۲). این کد در ستون folder_code نوشته می‌شود.
FOLDER_CODE_ORDER = [
    "remote",                  # ۱ - مدارک ارسالی از دفاتر پیشخوان
    "engineering",              # ۲ - مدارک مهندسی
    "AuditorReport",            # ۳ - مدارک مامور بازدید
    "CostReceiptDeposition",    # ۴ - مدارک گواهی دریافت هزینه‌ها
    "AnnounceCondition",        # ۵ - مدارک اعلام شرایط
    "committeeReport",          # ۶ - مدارک کارگروه
    "Contract",                 # ۷ - مدارک عقد قرارداد
    "SupervisionTableau",       # ۸ - مدارک نظارت تابلو
    "general",                  # ۹ - مدارک عمومی درخواست (بدون پوشه خاص، الگوی نام فایل)
    "meetingminutes",           # ۱۰ - مدارک صورت مجلس (بدون پوشه خاص، الگوی نام فایل)
    "dateAndTariff",            # ۱۱ - مدارک غیر مجاز
    "FileSerialNumber",         # ۱۲ - مدارک اشتراک بر اساس رمز رایانه
]
FOLDER_CODE_TO_NUMBER = {name: str(i + 1) for i, name in enumerate(FOLDER_CODE_ORDER)}

# کلمات کلیدی دسته‌هایی که با جستجوی مسیر (نه الگوی نام فایل) تشخیص داده
# می‌شوند؛ بدون حساسیت به حروف بزرگ/کوچک جستجو می‌شوند.
FOLDER_KEYWORD_CATEGORIES = [
    "remote",
    "engineering",
    "AuditorReport",
    "CostReceiptDeposition",
    "AnnounceCondition",
    "committeeReport",
    "Contract",
    "SupervisionTableau",
    "dateAndTariff",
    "FileSerialNumber",
]

# وقتی هیچ‌کدام از کلمات بالا در مسیر نبود، بر اساس الگوی نام فایل تشخیص
# می‌دهیم: یک عدد تنها → «general»، دو عدد با خط تیره → «meetingminutes»
# (روی هر کدام از پسوندهای مجاز در FILE_EXTENSIONS اعمال می‌شود)
_EXT_PATTERN = "|".join(re.escape(e.lstrip(".")) for e in FILE_EXTENSIONS)
GENERAL_FILENAME_PATTERN = re.compile(rf"^\D*\d+\.({_EXT_PATTERN})$", re.IGNORECASE)
MEETING_MINUTES_FILENAME_PATTERN = re.compile(rf"^\D*\d+[-_]\d+\.({_EXT_PATTERN})$", re.IGNORECASE)
# دقیقاً همان الگوی بالا، ولی با گروه‌بندی روی عدد دوم (شماره درخواست فرعی/orderDetailId)
_SUB_DOCUMENT_NUMBER_PATTERN = re.compile(rf"^\D*\d+[-_](\d+)\.({_EXT_PATTERN})$", re.IGNORECASE)



def _normalize_for_matching(text: str) -> str:
    """برای مقایسه‌ی بدون‌حساسیت: حروف کوچک، بدون فاصله/خط‌تیره/زیرخط.
    یعنی Auditor_Report ، Auditor-Report ، Auditor Report و AuditorReport
    همه یک چیز حساب می‌شوند."""
    return re.sub(r"[\s_\-]+", "", text).lower()


def _max_edits_allowed(keyword_len: int) -> int:
    """حداکثر فاصله‌ی ویرایشی (تعداد حرف جاافتاده/اضافه/جابه‌جا) که برای
    این طول کلمه قابل‌قبوله؛ عمداً محافظه‌کارانه است تا کلمات کاملاً
    متفاوت (که فقط چند حرف مشترک دارند، مثل هر دو کلمه‌ای که به Report
    ختم می‌شوند) اشتباهی با هم قاطی نشوند."""
    return max(1, keyword_len // 8)


def _edit_distance_within(a: str, b: str, max_dist: int) -> bool:
    """آیا فاصله‌ی ویرایشی (Levenshtein) بین a و b حداکثر max_dist است؟
    با خروج زودهنگام از هر سطر برای کارایی بهتر."""
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return False
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        curr = [i] + [0] * lb
        row_min = curr[0]
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            row_min = min(row_min, curr[j])
        if row_min > max_dist:
            return False
        prev = curr
    return prev[lb] <= max_dist


def _fuzzy_keyword_in_part(part_norm: str, keyword_norm: str) -> bool:
    """بررسی می‌کند آیا keyword_norm با تحمل حداکثر چند حرف تفاوت
    (بر اساس فاصله‌ی ویرایشی واقعی، نه شباهت کلی رشته)، به‌صورت یک
    زیررشته‌ی هم‌طول تقریبی در part_norm پیدا می‌شود."""
    n = len(keyword_norm)
    if n == 0:
        return False
    max_dist = _max_edits_allowed(n)
    for window_len in range(max(1, n - max_dist), n + max_dist + 1):
        for start in range(0, len(part_norm) - window_len + 1):
            window = part_norm[start:start + window_len]
            if _edit_distance_within(window, keyword_norm, max_dist):
                return True
    return False


def _iter_source_files(source_root: Path):
    """تمام فایل‌های زیر source_root که پسوندشان در FILE_EXTENSIONS است را
    برمی‌گرداند؛ بدون حساسیت به حروف بزرگ/کوچک پسوند (pdf/PDF/Pdf یکسان
    در نظر گرفته می‌شوند). فقط یک بار کل درخت پوشه‌ها پیمایش می‌شود."""
    exts = {e.lower() for e in FILE_EXTENSIONS}
    for f in source_root.rglob("*"):
        if not f.is_symlink() and f.is_file() and f.suffix.lower() in exts:
            yield f


logger = logging.getLogger("transfer_engine")
logger.setLevel(logging.INFO)
# هندلر فایل لاگ هنوز وصل نمی‌شود، چون به REPORT_DIR نیاز دارد که هنوز از
# کاربر گرفته نشده؛ این کار در configure_report_paths (پایین‌تر) انجام
# می‌شود، بلافاصله بعد از گرفتن مسیرها از کاربر.

CSV_BASE_NAME: Path
LOG_FILE: Path
MANIFEST_DB_FILE: Path


# ============================================================
# گرفتن مسیرها از خود کاربر (به‌جای هاردکد بودن در بالای فایل)
# ============================================================
def _prompt_for_path(prompt_text: str, must_exist: bool) -> Path:
    """از کاربر یک مسیر پوشه می‌گیرد و تا وقتی ورودی معتبر نباشد دوباره
    می‌پرسد.
    - must_exist=True یعنی پوشه باید از قبل روی دیسک وجود داشته باشد
      (برای پوشه مبدا لازم است، چون چیزی برای اسکن باید از قبل باشد).
    - must_exist=False یعنی لازم نیست پوشه از قبل وجود داشته باشد (بعداً
      خودش با mkdir ساخته می‌شود)؛ ولی اگر مسیر واردشده از قبل به‌عنوان
      یک «فایل» وجود داشته باشد (نه پوشه)، باز هم رد می‌شود."""
    while True:
        raw = input(prompt_text).strip().strip('"').strip("'")
        if not raw:
            print("   [خطا] مسیر نمی‌تواند خالی باشد؛ دوباره وارد کنید.\n")
            continue

        path = Path(raw)

        if path.exists() and not path.is_dir():
            print(f"   [خطا] «{path}» یک فایل است، نه یک پوشه. دوباره وارد کنید.\n")
            continue

        if must_exist and not path.exists():
            print(f"   [خطا] پوشه‌ی «{path}» پیدا نشد. دوباره وارد کنید.\n")
            continue

        return path


def _is_nested_or_same(path_a: Path, path_b: Path) -> bool:
    """آیا path_a همان path_b است یا داخل آن قرار دارد؟ برای جلوگیری از
    این‌که کاربر پوشه مقصد را همان پوشه مبدا یا زیرمجموعه‌ی آن بدهد: چون
    انتقال با جابه‌جایی (move) انجام می‌شود، اگر مقصد داخل مبدا باشد،
    فایلِ تازه‌جابه‌جاشده در دور اسکن بعدی دوباره به چشم می‌آید و دوباره
    جابه‌جا می‌شود -- تا بی‌نهایت."""
    try:
        path_a.resolve().relative_to(path_b.resolve())
        return True
    except ValueError:
        return False


def get_user_paths():
    """مسیرهای مبدا، مقصد و گزارش‌ها را از کاربر می‌پرسد و برمی‌گرداند.
    قبلاً این سه مسیر مستقیماً در کد (SOURCE_DIR/DEST_DIR/REPORT_DIR)
    هاردکد شده بودند."""
    print("=" * 60)
    print("لطفاً مسیرهای مورد نیاز را وارد کنید:")
    print("(می‌توانید مسیر را با گیومه یا بدون گیومه Paste کنید)")
    print("=" * 60)

    source_dir = _prompt_for_path("پوشه مبدا (جایی که فایل‌های ورودی آنجا هستند): ", must_exist=True)

    while True:
        dest_dir = _prompt_for_path("پوشه مقصد (جایی که فایل‌ها منتقل شوند): ", must_exist=False)
        if _is_nested_or_same(dest_dir, source_dir) or _is_nested_or_same(source_dir, dest_dir):
            print("   [خطا] پوشه مقصد نمی‌تواند همان پوشه مبدا یا داخل/والدِ آن باشد.\n")
            continue
        break

    report_dir = _prompt_for_path("پوشه گزارش‌ها و لاگ‌ها: ", must_exist=False)

    print()
    print("مسیرهای انتخاب‌شده:")
    print(f"  مبدا     : {source_dir}")
    print(f"  مقصد     : {dest_dir}")
    print(f"  گزارش‌ها  : {report_dir}")
    print()

    return source_dir, dest_dir, report_dir


def configure_report_paths(report_dir: Path):
    """بعد از گرفتن پوشه گزارش‌ها از کاربر، مسیرهای وابسته به آن (فایل
    CSV، فایل لاگ، پایگاه‌داده ازسرگیری) را می‌سازد، پوشه‌های لازم را
    ایجاد می‌کند، و هندلر لاگِ چرخشی را به logger وصل می‌کند. قبلاً همه‌ی
    این کار در زمان import ماژول، بر اساس REPORT_DIR هاردکد، انجام
    می‌شد."""
    global CSV_BASE_NAME, LOG_FILE, MANIFEST_DB_FILE

    CSV_BASE_NAME = report_dir / "transfer_log"
    LOG_FILE = report_dir / "transfer_errors.log"   # کنار بقیه گزارش‌های همین پروژه
    MANIFEST_DB_FILE = report_dir / "transferred_manifest.sqlite3"   # پایگاه داده فهرست فایل‌های منتقل‌شده برای ازسرگیری

    # ایجاد خودکار پوشه‌های گزارش و لاگ
    report_dir.mkdir(parents=True, exist_ok=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

    # لاگ چرخشی: هر فایل حداکثر ۲۰ مگابایت، تا ۲۰ فایل قدیمی نگه داشته
    # می‌شود (برخلاف basicConfig معمولی، این فایل هیچ‌وقت نامحدود بزرگ نمی‌شود)
    log_handler = logging.handlers.RotatingFileHandler(
        str(LOG_FILE), maxBytes=20 * 1024 * 1024, backupCount=20, encoding="utf-8"
    )
    log_handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logger.addHandler(log_handler)


# ============================================================
# نتیجه انتقال هر فایل
# ============================================================
@dataclass
class TransferResult:
    """حاصل یک انتقال موفق: مسیر مقصد و اندازه (برای مصارف داخلی/بازیابی
    اضطراری)، به‌همراه مقادیری که در گزارش CSV ثبت می‌شوند."""
    dst: Path
    size: int
    first_guid: str
    document_number: str
    sub_document_number: str
    second_guid: str
    folder_code: str
    timestamp: str


# ============================================================
# مدیریت فهرست ازسرگیری (Resume) -- مبتنی بر SQLite
# ============================================================
def _file_identity(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"Not a regular file: {path}")
    if not info.st_ino:
        raise OSError(f"Filesystem does not provide a stable file identity: {path}")
    return ":".join(map(str, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)))


def _sync_directory(path: Path):
    # Windows does not expose a portable directory fsync.
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _move_no_clobber(src: Path, dst: Path):
    if os.name == "nt":
        # Windows rename fails if the destination exists.
        src.rename(dst)
    else:
        # POSIX rename can replace a destination created after our existence
        # check. Link fails atomically on collision; finish() handles a crash
        # between linking and unlinking.
        os.link(src, dst, follow_symlinks=False)
        _sync_directory(dst.parent)
        src.unlink()


class ResumeManifest:
    """SQLite stores the intent before rename, and is the authoritative report."""

    CSV_HEADER = ["datetime", "source_fullpath", "first_guid", "document_number",
                  "sub_document_number", "second_guid", "folder_code"]

    def __init__(self, db_path: Path, rotate_limit: int):
        self.conn = sqlite3.connect(str(db_path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS done_files (rel_path TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS transfer_journal (
                id INTEGER PRIMARY KEY,
                source_root TEXT NOT NULL, dest_root TEXT NOT NULL,
                src TEXT NOT NULL, dst TEXT NOT NULL UNIQUE,
                identity TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                stamp TEXT NOT NULL, first_guid TEXT NOT NULL,
                doc TEXT NOT NULL, subdoc TEXT NOT NULL,
                second_guid TEXT NOT NULL, folder TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS journal_pending_src
                ON transfer_journal(src) WHERE state = 'pending';
            CREATE INDEX IF NOT EXISTS journal_pending_scope
                ON transfer_journal(source_root, dest_root) WHERE state = 'pending';
            CREATE TABLE IF NOT EXISTS dirty_report_parts (part INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS journal_config (
                key TEXT PRIMARY KEY, value INTEGER NOT NULL
            );
        """)
        if rotate_limit < 1:
            self.close()
            raise ValueError("CSV_ROTATE_LIMIT must be positive")
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO journal_config VALUES ('rotate_limit', ?)", (rotate_limit,)
            )
            previous_limit = self.conn.execute(
                "SELECT value FROM journal_config WHERE key='rotate_limit'"
            ).fetchone()[0]
        if previous_limit != rotate_limit:
            self.close()
            raise ValueError(f"Existing journal requires CSV_ROTATE_LIMIT={previous_limit}")

    def is_legacy_done(self, rel_path: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM done_files WHERE rel_path = ?", (rel_path,)
        ).fetchone() is not None

    def stage(self, source_root, dest_root, src, result, identity):
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT id, dest_root FROM transfer_journal WHERE src=? AND state='pending'",
                (str(src),),
            ).fetchone()
            if row:
                if row["dest_root"] != str(dest_root):
                    raise OSError(f"Pending move for {src} belongs to a different destination")
                return row["id"]
            cursor = self.conn.execute("""
                INSERT INTO transfer_journal
                    (source_root, dest_root, src, dst, identity, stamp, first_guid,
                     doc, subdoc, second_guid, folder)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (str(source_root), str(dest_root), str(src), str(result.dst), identity,
                  result.timestamp, result.first_guid, result.document_number,
                  result.sub_document_number, result.second_guid, result.folder_code))
            return cursor.lastrowid

    def pending(self, source_root, dest_root):
        return self.conn.execute("""
            SELECT id FROM transfer_journal
            WHERE state='pending' AND source_root=? AND dest_root=? ORDER BY id
        """, (str(source_root), str(dest_root))).fetchall()

    def finish(self, transfer_id, rotate_limit):
        # Serialize recovery and the rename against another process using this journal.
        # The pending row was committed in stage(), before this transaction started.
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT * FROM transfer_journal WHERE id=?", (transfer_id,)
            ).fetchone()
            if row["state"] == "moved":
                return False
            src, dst = Path(row["src"]), Path(row["dst"])
            if (not _is_nested_or_same(src.resolve(), Path(row["source_root"])) or
                    not _is_nested_or_same(dst.resolve(), Path(row["dest_root"]))):
                raise OSError("Source or destination escaped its configured root")
            source_identity, dest_identity = _file_identity(src), _file_identity(dst)
            expected = row["identity"]
            if dest_identity == expected:
                if source_identity == expected:
                    # POSIX link succeeded, but unlink did not complete.
                    _sync_directory(dst.parent)
                    src.unlink()
                # Otherwise the exact staged file already reached the destination;
                # a new file at the old name is not touched.
            elif source_identity == expected and dest_identity is None:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.parent.stat().st_dev != src.stat().st_dev:
                    raise OSError("Source and destination must be on the same filesystem")
                _move_no_clobber(src, dst)
                if _file_identity(dst) != expected:
                    raise OSError(f"Could not verify the moved file: {dst}")
            else:
                raise OSError(f"Move needs manual reconciliation: {src} -> {dst}")
            _sync_directory(dst.parent)
            if src.parent.exists():
                _sync_directory(src.parent)
            self.conn.execute("UPDATE transfer_journal SET state='moved' WHERE id=?", (transfer_id,))
            self.conn.execute("INSERT OR IGNORE INTO dirty_report_parts VALUES (?)",
                              ((transfer_id - 1) // rotate_limit,))
            return True

    def export_reports(self, base_name, rotate_limit):
        parts = self.conn.execute("SELECT part FROM dirty_report_parts ORDER BY part").fetchall()
        for (part,) in parts:
            target = base_name.parent / f"{base_name.name}_v2_part{part:04d}.csv"
            temp = target.with_name(f".{target.name}.{uuid.uuid4()}.tmp")
            try:
                # Mark clean only after the new complete part has been flushed and published.
                # If interrupted, the part is regenerated from SQLite, not appended twice.
                with self.conn:
                    self.conn.execute("BEGIN IMMEDIATE")
                    if not self.conn.execute(
                        "SELECT 1 FROM dirty_report_parts WHERE part=?", (part,)
                    ).fetchone():
                        continue
                    rows = self.conn.execute("""
                        SELECT stamp, src, first_guid, doc, subdoc, second_guid, folder
                        FROM transfer_journal
                        WHERE id > ? AND id <= ? AND state='moved' ORDER BY id
                    """, (part * rotate_limit, (part + 1) * rotate_limit))
                    with temp.open("x", encoding="utf-8-sig", newline="") as output:
                        writer = csv.writer(output)
                        writer.writerow(self.CSV_HEADER)
                        writer.writerows(rows)
                        output.flush()
                        os.fsync(output.fileno())
                    temp.replace(target)
                    _sync_directory(target.parent)
                    self.conn.execute("DELETE FROM dirty_report_parts WHERE part=?", (part,))
            finally:
                temp.unlink(missing_ok=True)

    def close(self):
        self.conn.close()


# ============================================================
# هسته انتقال
# ============================================================
class TransferEngine:
    """انتقال فایل‌ها بدون حفظ ساختار پوشه‌ای مبدا؛ فایل‌ها فقط بر اساس تاریخ و ساعت
    لحظه انتقال (سال/ماه/روز/ساعت/دقیقه/ثانیه) در مقصد دسته‌بندی می‌شوند.
    از ازسرگیری پس از قطع برنامه هم پشتیبانی می‌کند."""

    def __init__(self, source: Path, dest: Path, dry_run: bool):
        self.source = source.resolve()
        self.dest = dest.resolve()
        self.dry_run = dry_run
        self.manifest = None if dry_run else ResumeManifest(MANIFEST_DB_FILE, CSV_ROTATE_LIMIT)
        self.stats = {
            "total": 0,
            "transferred": 0,
            "skipped_resume": 0,
            "skipped_not_stable": 0,
            "dry_run": 0,
            "errors": 0,
        }
        self.total_files = 0
        self.cycle_number = 0

    # --------------------------------------------------------
    def _call_with_retries(self, func, description: str):
        """مثل _try_with_retries ولی برای عملیاتی که خودِ نتیجه‌اش لازم است
        (مثل خودِ انتقال فایل، نه فقط ثبت گزارش). اگر موفق شود، مقدار
        بازگشتی func را برمی‌گرداند. اگر همه تلاش‌ها شکست بخورند، آخرین
        استثنا دوباره raise می‌شود تا فراخوان مثل قبل با except بگیردش."""
        last_error = None
        for attempt in range(1, REPORT_RETRY_ATTEMPTS + 1):
            try:
                return func()
            except Exception as e:
                last_error = e
                if attempt < REPORT_RETRY_ATTEMPTS:
                    time.sleep(REPORT_RETRY_DELAY_SECONDS)
        logger.error(
            f"«{description}» پس از {REPORT_RETRY_ATTEMPTS} تلاش ناموفق ماند؛ آخرین خطا: {last_error}"
        )
        raise last_error

    # --------------------------------------------------------
    def _is_file_stable(self, src: Path) -> bool:
        """بررسی می‌کند آیا از آخرین تغییر فایل حداقل STABLE_FILE_MIN_AGE_SECONDS
        گذشته یا نه. اگر فایل هنوز در حال نوشتن باشد (مثلاً یک برنامه دیگر
        دارد رویش کپی می‌کند)، این تابع False برمی‌گرداند تا آن فایل در همین
        دور نادیده گرفته شود و در دور بعدی دوباره بررسی شود."""
        try:
            age = time.time() - src.stat().st_mtime
        except OSError:
            return False
        return age >= STABLE_FILE_MIN_AGE_SECONDS

    # --------------------------------------------------------
    def _extract_document_number(self, src: Path):
        try:
            parts = src.relative_to(self.source).parts
        except ValueError:
            parts = src.parts

        full_path_text = "/".join(parts)

        for i, part in enumerate(parts):
            if part.lower() in DOCUMENT_NUMBER_ANCHORS and i + 1 < len(parts):
                match = re.search(r"\d+", parts[i + 1])
                if match:
                    return match.group(0), "پوشه بعد از Order/FileSerialNumber"

        fallback_match = re.search(r"\d{6,}", full_path_text)
        if fallback_match:
            return fallback_match.group(0), "آخرین راه‌حل (بدون الگوی خاص)"

        return "0", "یافت‌نشد"

    # --------------------------------------------------------
    def _extract_sub_document_number(self, src: Path) -> str:
        """شماره درخواست فرعی (orderDetailId) را استخراج می‌کند؛ این شماره
        فقط برای «مدارک صورت مجلس» معنا دارد، جایی که اسم فایل به شکل
        <شماره‌درخواست>-<شماره‌فرعی>.pdf است (طبق سند: customerOrder +
        "-" + orderDetailId). قبلاً این عدد دوم اصلاً استخراج نمی‌شد و در
        ستون document_number فقط شماره درخواست اصلی (تکراری برای همه
        مدارک صورت‌مجلس یک درخواست) ثبت می‌شد -- همین باعث می‌شد نشود از
        روی گزارش CSV، مدارک صورت‌مجلس یک درخواست را از هم تشخیص داد.
        برای مدارکی که این الگو را ندارند، "0" برمی‌گرداند."""
        match = _SUB_DOCUMENT_NUMBER_PATTERN.match(src.name)
        return match.group(1) if match else "0"

    # --------------------------------------------------------
    def _extract_folder_code(self, src: Path):
        """
        ترتیب اولویت (طبق تصمیم صریح: الگوی نام فایل صورت‌مجلس مهم‌تر از
        کلمه‌کلیدی پوشه است): اگر اسم فایل دقیقاً الگوی «دو عدد با خط‌تیره»
        (مثل 541002237-542712802.pdf) را داشته باشد، همیشه صورت‌مجلس تشخیص
        داده می‌شود -- حتی اگر پوشه‌ی والدش اسمش شامل کلمه‌کلیدی دیگری مثل
        remote باشد (چون در داده واقعی، یک پوشه‌ی "..._remote" می‌تواند هم
        فایل واقعی "-remote.pdf" داشته باشد و هم چند فایل صورت‌مجلس دیگر).
        این الگو فقط با اعداد در هر دو طرف match می‌شود، پس با اسم فایل‌های
        "-remote.pdf" یا نام‌های ۸ دسته‌ی دیگر (که فقط یک رشته عدد دارند)
        هیچ‌وقت تداخل نمی‌کند -- تست شده.

        الگوی «عمومی» (تک‌عدد) عمداً همینجا بالا نیامده، چون با اسم‌هایی مثل
        engineering_902524466.pdf هم تطبیق پیدا می‌کند و باعث خراب شدن
        تشخیص ۸ دسته‌ی دیگر می‌شود؛ آن الگو همچنان آخرین اولویت باقی می‌ماند.
        """
        try:
            parts = src.relative_to(self.source).parts
        except ValueError:
            parts = src.parts
        full_path_text = "/".join(parts)
        full_path_norm = _normalize_for_matching(full_path_text)

        # اشتراک (FileSerialNumber) همیشه بالاترین اولویت را دارد، چون ریشه‌ی
        # پوشه‌اش کاملاً مشخص و بدون ابهام است -- حتی اگر اسم فایلش هم شکل
        # «دو عدد با خط‌تیره» را داشته باشد (مثل 7391685-1598339201044.pdf)،
        # نباید با صورت‌مجلس اشتباه گرفته شود
        if _normalize_for_matching("FileSerialNumber") in full_path_norm:
            return FOLDER_CODE_TO_NUMBER["FileSerialNumber"], "FileSerialNumber"

        if MEETING_MINUTES_FILENAME_PATTERN.match(src.name):
            return FOLDER_CODE_TO_NUMBER["meetingminutes"], "meetingminutes"

        for category in FOLDER_KEYWORD_CATEGORIES:
            if _normalize_for_matching(category) in full_path_norm:
                return FOLDER_CODE_TO_NUMBER[category], category

        for part in parts:
            part_norm = _normalize_for_matching(part)
            for category in FOLDER_KEYWORD_CATEGORIES:
                if _fuzzy_keyword_in_part(part_norm, _normalize_for_matching(category)):
                    return FOLDER_CODE_TO_NUMBER[category], category

        if GENERAL_FILENAME_PATTERN.match(src.name):
            return FOLDER_CODE_TO_NUMBER["general"], "general"

        return "0", "نامشخص"

    # --------------------------------------------------------
    def transfer_file(self, src: Path) -> TransferResult:
        now = datetime.now()
        time_folders = (
            Path(f"{now.year:04d}")
            / f"{now.month:02d}"
            / f"{now.day:02d}"
            / f"{now.hour:02d}"
            / f"{now.minute:02d}"
            / f"{now.second:02d}"
        )
        first_guid = uuid.uuid4()
        second_guid = uuid.uuid4()
        new_name = f"{first_guid}{src.suffix.lower()}"
        dst = self.dest / time_folders / new_name
        identity = _file_identity(src)
        if identity is None:
            raise FileNotFoundError(src)
        size = int(identity.split(":")[2])

        document_number, match_method = self._extract_document_number(src)
        sub_document_number = self._extract_sub_document_number(src)
        folder_code, folder_category = self._extract_folder_code(src)
        result = TransferResult(
            dst=dst,
            size=size,
            first_guid=str(first_guid),
            document_number=document_number,
            sub_document_number=sub_document_number,
            second_guid=str(second_guid),
            folder_code=folder_code,
            timestamp=now.strftime("%Y-%m-%d %H:%M:%S"),
        )

        if self.dry_run:
            return result

        transfer_id = self.manifest.stage(self.source, self.dest, src, result, identity)
        self.manifest.finish(transfer_id, CSV_ROTATE_LIMIT)
        return result

    # --------------------------------------------------------
    def _run_one_cycle(self):
        """یک دور کامل: یک‌بار مسیر مبدا را می‌گردد (نه دو بار)، فایل‌های
        پایدار را منتقل می‌کند، و آمار همین دور را چاپ می‌کند."""
        start = time.time()
        self.cycle_number += 1

        if RUN_CONTINUOUSLY:
            print(f"\n########## دور شماره {self.cycle_number} ##########")

        print(f"در حال یافتن فایل‌ها (پسوندهای مجاز: {', '.join(FILE_EXTENSIONS)}) ...")
        self.stats = {k: 0 for k in self.stats}
        if self.manifest:
            for (transfer_id,) in self.manifest.pending(self.source, self.dest):
                try:
                    self.manifest.finish(transfer_id, CSV_ROTATE_LIMIT)
                except OSError as exc:
                    self.stats["errors"] += 1
                    logger.error("Pending transfer %s: %s", transfer_id, exc)

        # فقط یک بار کل درخت پوشه‌ها پیمایش می‌شود؛ نتیجه در حافظه نگه داشته
        # می‌شود تا هم برای شمارش کل و هم برای پردازش واقعی استفاده شود
        # (به‌جای پیمایش دوباره‌ی جداگانه برای شمارش، مثل نسخه قبلی)
        files = list(_iter_source_files(self.source))
        self.total_files = len(files)
        print(f"تعداد کل فایل‌ها: {self.total_files:,}")
        print()

        if not self.dry_run:
            self.dest.mkdir(parents=True, exist_ok=True)

        mode = "شبیه‌سازی (DRY RUN)" if self.dry_run else "اجرای واقعی"
        print("=" * 60)
        print(f"موتور انتقال فایل | حالت: {mode}")
        print(f"مبدا : {self.source}")
        print(f"مقصد : {self.dest}")
        print("=" * 60)
        logger.info(f"شروع دور {self.cycle_number} | حالت: {mode} | تعداد فایل: {self.total_files}")

        for src in files:
            self.stats["total"] += 1

            if self.stats["total"] % PROGRESS_EVERY == 0:
                self._print_progress(start)

            rel_key = str(src.relative_to(self.source))

            if self.manifest and self.manifest.is_legacy_done(rel_key):
                self.stats["skipped_resume"] += 1
                continue

            # اگر فایل به‌تازگی تغییر کرده (احتمالاً هنوز در حال نوشتن است)،
            # این دور رد می‌شود؛ دور بعدی دوباره بررسی خواهد شد
            if not self.dry_run and not self._is_file_stable(src):
                self.stats["skipped_not_stable"] += 1
                continue

            try:
                # خودِ انتقال هم مثل نوشتن گزارش، در برابر خطاهای موقتی تلاش مجدد می‌کند
                result = self._call_with_retries(
                    lambda: self.transfer_file(src), f"انتقال «{src}»"
                )
            except Exception as e:
                self.stats["errors"] += 1
                logger.error(f"خطا در انتقال فایل «{src}» (پس از تلاش مجدد): {e}")
                continue

            if self.dry_run:
                self.stats["dry_run"] += 1
            else:
                self.stats["transferred"] += 1

        if self.manifest:
            try:
                self.manifest.export_reports(CSV_BASE_NAME, CSV_ROTATE_LIMIT)
            except OSError as exc:
                self.stats["errors"] += 1
                logger.error("CSV export incomplete; SQLite retains transfer records: %s", exc)

        elapsed = time.time() - start
        self._print_summary(elapsed)

    # --------------------------------------------------------
    def run(self):
        """نقطه ورود اصلی: بسته به RUN_CONTINUOUSLY، یا فقط یک دور اجرا
        می‌کند و خارج می‌شود، یا به‌صورت شبانه‌روزی (حلقه پیوسته با فاصله
        SCAN_INTERVAL_SECONDS بین هر دور) ادامه می‌دهد."""
        if not self.source.exists():
            print(f"[خطا] پوشه مبدا یافت نشد: {self.source}")
            sys.exit(1)

        try:
            if not RUN_CONTINUOUSLY:
                self._run_one_cycle()
            else:
                logger.info("برنامه در حالت شبانه‌روزی (حلقه پیوسته) شروع به کار کرد")
                while True:
                    self._run_one_cycle()
                    print(f"\nپایان دور {self.cycle_number}. {SCAN_INTERVAL_SECONDS} ثانیه تا دور بعدی صبر می‌کنم... "
                          f"(برای توقف کامل Ctrl+C بزنید)")
                    time.sleep(SCAN_INTERVAL_SECONDS)
        except KeyboardInterrupt:
            print("\n[توقف] عملیات توسط کاربر متوقف شد. "
                  "با اجرای مجدد، فایل‌های قبلاً منتقل‌شده به‌طور خودکار رد می‌شوند.")
            logger.warning("توقف دستی توسط کاربر")
        finally:
            if self.manifest:
                self.manifest.close()

    # --------------------------------------------------------
    def _print_progress(self, start: float):
        elapsed = time.time() - start
        speed = self.stats["total"] / elapsed if elapsed > 0 else 0
        percent = (
            min(self.stats["total"] / self.total_files * 100, 100)
            if self.total_files else 0
        )
        remaining = max(self.total_files - self.stats["total"], 0)
        eta_seconds = remaining / speed if speed > 0 else 0

        print("\n" + "=" * 55)
        print(f"پیشرفت          : {self.stats['total']:,} / {self.total_files:,} ({percent:.2f}%)")
        print(f"منتقل‌شده        : {self.stats['transferred']:,}")
        print(f"ردشده (ازسرگیری) : {self.stats['skipped_resume']:,}")
        print(f"رد شده (در حال نوشتن): {self.stats['skipped_not_stable']:,}")
        print(f"خطاها            : {self.stats['errors']:,}")
        print(f"سرعت             : {speed:.2f} فایل بر ثانیه")
        print(f"زمان سپری‌شده     : {timedelta(seconds=int(elapsed))}")
        print(f"زمان باقی‌مانده   : {timedelta(seconds=int(eta_seconds))} (تخمینی برای همین اجرا)")
        print("=" * 55)

    # --------------------------------------------------------
    def _print_summary(self, elapsed: float):
        print("\n" + "=" * 60)
        print("خلاصه عملیات:")
        print(f"  کل فایل‌های بررسی‌شده : {self.stats['total']:,}")
        print(f"  منتقل‌شده             : {self.stats['transferred']:,}")
        print(f"  ردشده (Resume)        : {self.stats['skipped_resume']:,}")
        print(f"  ردشده (در حال نوشتن)  : {self.stats['skipped_not_stable']:,}")
        print(f"  شبیه‌سازی‌شده          : {self.stats['dry_run']:,}")
        print(f"  خطاها                 : {self.stats['errors']:,}")
        print(f"  زمان اجرا             : {elapsed:,.1f} ثانیه")
        print("=" * 60)
        if self.stats["errors"]:
            print(f"[هشدار] جزئیات خطاها در فایل {LOG_FILE} ثبت شده است.")
        if self.dry_run:
            print("[یادآوری] برای اجرای واقعی، برنامه را با --execute اجرا کنید.")
        logger.info(f"پایان دور {self.cycle_number} | آمار: {self.stats}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Preview or move document files.")
    parser.add_argument("--execute", action="store_true", help="Allow real moves")
    parser.add_argument("--watch", action="store_true", help="Repeat the scan continuously")
    args = parser.parse_args()
    RUN_CONTINUOUSLY = args.watch
    try:
        SOURCE_DIR, DEST_DIR, REPORT_DIR = get_user_paths()
    except KeyboardInterrupt:
        print("\n[توقف] عملیات توسط کاربر لغو شد.")
        sys.exit(0)

    configure_report_paths(REPORT_DIR)

    engine = TransferEngine(SOURCE_DIR, DEST_DIR, dry_run=not args.execute)
    engine.run()
