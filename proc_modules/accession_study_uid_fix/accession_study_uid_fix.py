"""
accession_study_uid_fix.py
==========================
Mercure processing module that fixes the StudyInstanceUID of incoming DICOM
objects whose Accession Number is correct but whose StudyInstanceUID does not
match the corresponding study in PACS.

For each incoming series:
  1. Read the Accession Number (0008,0050) from the first DICOM file.
  2. Query the configured PACS via QIDO-RS by Accession Number to retrieve the
     correct StudyInstanceUID (0020,000D).
  3. Overwrite StudyInstanceUID on every file in the series with the value
     returned from PACS, then save to the output folder.

Authentication mirrors mercure's own dicomweb target:
  - If `gcp_service_account_json_path` is set, a Google service account JSON
    file at that path is used to build an OAuth-authorized session via
    google-auth (scope: cloud-healthcare). The path must point inside the
    container; mount the same key file mercure uses via the module's
    `additional_volumes` (set on the module config in the mercure UI).
  - Otherwise, optional HTTP basic auth via `username` / `password`.
  - Otherwise, anonymous.

task.json `process.settings`:
  pacs_qido_url                 - QIDO-RS base URL (required)
                                  e.g. for Google Healthcare:
                                  "https://healthcare.googleapis.com/v1/projects/<PROJECT>/locations/<LOC>/datasets/<DS>/dicomStores/<STORE>/dicomWeb"
  gcp_service_account_json_path - path inside the container to the SA JSON key
  gcp_auth_scopes               - optional list of OAuth scopes (default:
                                  ["https://www.googleapis.com/auth/cloud-healthcare"])
  username, password            - optional HTTP basic auth (used only if no SA key)
  timeout                       - HTTP timeout in seconds (default: 30)
  on_missing                    - "passthrough" (default) | "fail"
                                  what to do if PACS returns 0 studies for the
                                  accession; passthrough copies files unchanged
  on_multiple                   - "fail" (default) | "first"
                                  what to do if PACS returns >1 study
"""

import json
import os
import shutil
import sys
from pathlib import Path

import pydicom
import requests


ACCESSION_TAG = "00080050"
STUDY_UID_TAG = "0020000D"
DEFAULT_GCP_SCOPES = ["https://www.googleapis.com/auth/cloud-healthcare"]


def build_session(settings):
    """Return a requests.Session authenticated according to settings."""
    sa_path = settings.get("gcp_service_account_json_path")
    if sa_path:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        if not Path(sa_path).exists():
            raise FileNotFoundError(
                f"GCP service account JSON not found at {sa_path}. "
                "Mount the key into the container via additional_volumes."
            )
        scopes = settings.get("gcp_auth_scopes") or DEFAULT_GCP_SCOPES
        credentials = service_account.Credentials.from_service_account_file(
            sa_path, scopes=scopes
        )
        print(f"Using GCP service account auth from {sa_path}")
        return AuthorizedSession(credentials)

    session = requests.Session()
    if settings.get("username"):
        session.auth = (settings["username"], settings.get("password", ""))
        print("Using HTTP basic auth")
    else:
        print("Using anonymous HTTP (no auth configured)")
    return session


def query_study_uid_by_accession(session, accession, settings):
    """Query PACS via QIDO-RS for studies matching the given accession number.

    Returns the StudyInstanceUID string, or None if not found.
    Raises RuntimeError on multiple matches when on_multiple == "fail".
    """
    qido_url = settings["pacs_qido_url"].rstrip("/") + "/studies"
    params = {
        "AccessionNumber": accession,
        "includefield": STUDY_UID_TAG,
        "limit": 10,
    }
    headers = {"Accept": "application/dicom+json"}

    response = session.get(
        qido_url, params=params, headers=headers, timeout=settings["timeout"]
    )

    if response.status_code == 204 or not response.content:
        return None
    response.raise_for_status()

    studies = response.json()
    if not studies:
        return None

    study_uids = []
    for study in studies:
        tag = study.get(STUDY_UID_TAG, {})
        values = tag.get("Value", [])
        if values:
            study_uids.append(values[0])

    if not study_uids:
        return None

    if len(study_uids) > 1:
        if settings["on_multiple"] == "first":
            print(
                f"Warning: PACS returned {len(study_uids)} studies for "
                f"accession {accession}; using the first: {study_uids[0]}"
            )
            return study_uids[0]
        raise RuntimeError(
            f"PACS returned {len(study_uids)} studies for accession {accession}: "
            f"{study_uids}"
        )

    return study_uids[0]


def process_series(series_files, in_folder, out_folder, new_study_uid):
    """Rewrite StudyInstanceUID on every file in the series and save it."""
    for filename in series_files:
        src = Path(in_folder) / filename
        dst = Path(out_folder) / filename
        ds = pydicom.dcmread(src)
        ds.StudyInstanceUID = new_study_uid
        ds.save_as(dst)


def passthrough_series(series_files, in_folder, out_folder):
    """Copy files unchanged to the output folder."""
    for filename in series_files:
        shutil.copy2(Path(in_folder) / filename, Path(out_folder) / filename)


def collect_series(in_folder):
    """Group DICOM files by series UID prefix (mercure naming: SERIESUID#FILEUID.dcm)."""
    series = {}
    for entry in os.scandir(in_folder):
        if entry.is_dir() or not entry.name.endswith(".dcm"):
            continue
        series_key = entry.name.split("#", 1)[0]
        series.setdefault(series_key, []).append(entry.name)
    return series


def get_accession(series_files, in_folder):
    """Read AccessionNumber from the first file in the series."""
    first = Path(in_folder) / series_files[0]
    ds = pydicom.dcmread(first, stop_before_pixels=True)
    return getattr(ds, "AccessionNumber", None)


def load_settings(in_folder):
    try:
        with open(Path(in_folder) / "task.json", "r") as f:
            task = json.load(f)
    except Exception as exc:
        print(f"Error: failed to read task.json: {exc}")
        sys.exit(1)

    settings = {
        "pacs_qido_url": "",
        "gcp_service_account_json_path": "",
        "gcp_auth_scopes": None,
        "username": "",
        "password": "",
        "timeout": 30,
        "on_missing": "passthrough",
        "on_multiple": "fail",
    }
    if task.get("process"):
        settings.update(task["process"].get("settings", {}))

    if not settings["pacs_qido_url"]:
        print("Error: pacs_qido_url is not configured in task.json settings")
        sys.exit(1)
    if settings["on_missing"] not in ("fail", "passthrough"):
        print(f"Error: invalid on_missing value: {settings['on_missing']}")
        sys.exit(1)
    if settings["on_multiple"] not in ("fail", "first"):
        print(f"Error: invalid on_multiple value: {settings['on_multiple']}")
        sys.exit(1)

    return settings


def main(argv=sys.argv[1:]):
    print("Accession-based StudyInstanceUID Fix - Starting")

    if len(argv) < 2:
        print("Usage: accession_study_uid_fix [input-folder] [output-folder]")
        sys.exit(1)

    in_folder, out_folder = argv[0], argv[1]
    if not Path(in_folder).exists() or not Path(out_folder).exists():
        print("Error: IN/OUT paths do not exist")
        sys.exit(1)

    settings = load_settings(in_folder)
    print(f"PACS QIDO-RS URL: {settings['pacs_qido_url']}")
    print(f"on_missing={settings['on_missing']}, on_multiple={settings['on_multiple']}")

    try:
        session = build_session(settings)
    except Exception as exc:
        print(f"Error: failed to build authenticated session: {exc}")
        sys.exit(1)

    series = collect_series(in_folder)
    if not series:
        print("No DICOM files found in input folder; nothing to do")
        return

    accession_to_study_uid = {}
    processed = 0

    for series_key, files in series.items():
        accession = get_accession(files, in_folder)
        if not accession:
            print(
                f"Warning: series {series_key} has no AccessionNumber; "
                f"applying on_missing={settings['on_missing']}"
            )
            if settings["on_missing"] == "passthrough":
                passthrough_series(files, in_folder, out_folder)
                processed += len(files)
                continue
            sys.exit(1)

        if accession in accession_to_study_uid:
            study_uid = accession_to_study_uid[accession]
        else:
            try:
                study_uid = query_study_uid_by_accession(session, accession, settings)
            except requests.RequestException as exc:
                print(f"Error: PACS query failed for accession {accession}: {exc}")
                sys.exit(1)
            accession_to_study_uid[accession] = study_uid

        if not study_uid:
            print(
                f"No study found in PACS for accession {accession} "
                f"(on_missing={settings['on_missing']})"
            )
            if settings["on_missing"] == "passthrough":
                passthrough_series(files, in_folder, out_folder)
                processed += len(files)
                continue
            sys.exit(1)

        print(
            f"Accession {accession}: rewriting StudyInstanceUID -> {study_uid} "
            f"for {len(files)} file(s) in series {series_key}"
        )
        process_series(files, in_folder, out_folder, study_uid)
        processed += len(files)

    print(f"Processed {processed} DICOM file(s) across {len(series)} series")
    print("Accession-based StudyInstanceUID Fix - Complete")


if __name__ == "__main__":
    main()
