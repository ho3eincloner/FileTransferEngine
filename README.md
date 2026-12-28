# FileTransferEngine

A Python utility for moving document files between directories, deriving metadata from file paths, recording transfer reports and tracking completed source paths in SQLite. Designed for batch-processing experiments; large-scale throughput and end-to-end integrity are not independently benchmarked in this repository.

> **Important: the checked-in defaults are `DRY_RUN = False` and `RUN_CONTINUOUSLY = True`. Running the original script can move source files immediately and keep scanning. Start only with disposable synthetic files and a separate working copy configured for dry-run. Do not run against real archives from these instructions.**

## What the current code does

- Scans the source tree once per cycle for PDF, TIFF, JPEG and PNG extensions (case-insensitive).
- Derives document and category metadata from paths and names; this is path-based metadata, not content classification.
- Builds a destination path from the transfer timestamp and a UUID-based filename.
- Uses `Path.replace` to move files during live mode; it is not a copy operation and may fail across filesystems.
- In live mode, skips recently modified files by age, retries temporary failures, writes CSV rows and records completed relative source paths in SQLite.
- Creates UTF-8-BOM CSV reports, rotating at 50,000 rows, and a rotating error log.

## Safe dry-run preview

Python 3.9 or later; the script imports Python standard-library modules only. Work in a separate disposable copy of the script, not the original checkout.

1. Create three distinct scratch directories for sample source, destination and reports. Put a few synthetic files with supported extensions in the source directory. Use no customer data.
2. In the **disposable copy** of `main.py` only, set:
   ```python
   DRY_RUN = True
   RUN_CONTINUOUSLY = False
   ```
3. Run the disposable copy:
   ```console
   python main.py
   ```
4. At the Persian prompts, enter the scratch source, destination and report directories in that order. The source must already exist. The destination must be separate from the source (not its parent, child or the same path).
5. Confirm the console reports simulation mode. Compare source filenames and bytes before and after the dry-run, and verify that no destination files were written.

Dry-run derives candidate destinations and metadata, increments a simulation count, and creates or opens log, CSV and SQLite files in the report directory. It does **not** move source files, write successful-transfer CSV rows, or mark new paths as completed. It still reads an existing resume manifest, and it does not apply the live-mode file age check. Use a fresh report directory for an independent preview. Do not interpret dry-run as a complete proposed transfer manifest or proof of safe live migration.

## Configuration reference

| Setting | Checked-in default | Meaning |
|---|---:|---|
| `DRY_RUN` | `False` | Live move; set `True` only in a disposable copy for a safe preview. |
| `RUN_CONTINUOUSLY` | `True` | Repeats scans; set `False` in the preview copy for one cycle. |
| `SCAN_INTERVAL_SECONDS` | 300 | Delay between continuous scans. |
| `STABLE_FILE_MIN_AGE_SECONDS` | 15 | Minimum modification age for a live move; not a lock or write-completion guarantee. |
| `CSV_ROTATE_LIMIT` | 50,000 | Maximum CSV data rows per report part. |

## Output and integrity limitations

- `transfer_log_*_partNNN.csv` records successful live moves with timestamp, original path, GUIDs and extracted document metadata. The CSV is not a full destination-hash verification record.
- `transfer_errors.log` records activity and failures (20 MiB rotation, up to 20 backups).
- `transferred_manifest.sqlite3` stores completed relative source paths, not a content hash.
- Moving, writing the CSV and committing SQLite are separate steps. A failure after a move can leave an unlogged transfer requiring manual reconciliation; the resume mechanism is not a transaction.
- No independent destination-byte hash comparison is performed. A replaced or changed source path may be skipped if it is already recorded in the manifest. Do not reuse the report directory across unrelated migrations.
- Each scan materializes the file list in memory. No measured million-file or target-server benchmark is provided.

This repository is an engineering sample. A live migration, crash-consistency redesign, destination verification and resource benchmarking require separate testing and explicit approval.
