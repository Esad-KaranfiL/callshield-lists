import json
import os
from datetime import datetime, timezone
from pathlib import Path
import firebase_admin
from firebase_admin import credentials, firestore

ROOT = Path(__file__).resolve().parent.parent
SEED_DIR = ROOT / "seed"
LISTS_DIR = ROOT / "lists"
LISTS_DIR.mkdir(parents=True, exist_ok=True)


def init_firestore():
    raw_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    cred_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if raw_json:
        cred = credentials.Certificate(json.loads(raw_json))
    elif cred_file:
        cred = credentials.Certificate(cred_file)
    else:
        raise RuntimeError("Missing FIREBASE_SERVICE_ACCOUNT_JSON or GOOGLE_APPLICATION_CREDENTIALS")
    if not firebase_admin._apps:
        firebase_admin.initialize_app(cred)
    return firestore.client()


def load_json_if_exists(path: Path):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return []


def main():
    db = init_firestore()
    now_iso = datetime.now(timezone.utc).isoformat()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    # Always include TR + any country document present in Firestore
    country_codes = {"TR"}
    for doc in db.collection("countries").list_documents():
        code = doc.id.strip().upper()
        if len(code) == 2 and code.isalpha():
            country_codes.add(code)

    index_summary = {"updatedAt": now_iso, "countries": {}, "reportsLast24h": 0, "quotaAlert": False}
    cutoff_ms = now_ms - (24 * 60 * 60 * 1000)
    total_reports_24h = 0

    for cc in sorted(country_codes):
        spam_map = {}
        prefix_map = {}

        # 1. Load baseline open-source seed for TR
        if cc == "TR":
            for item in load_json_if_exists(SEED_DIR / "tr_spam_seed.json"):
                spam_map[item["phoneNumber"]] = {
                    "phoneNumber": item["phoneNumber"],
                    "category": item.get("category", "SCAM"),
                    "reportCount": int(item.get("reportCount", 10)),
                    "label": item.get("label", "TR Topluluk Listesi"),
                    "lastReportedAtMillis": now_ms,
                }
            for block in load_json_if_exists(SEED_DIR / "tr_prefix_seed.json"):
                prefix_map[block["prefix"]] = {
                    "prefix": block["prefix"],
                    "category": block.get("category", "SCAM"),
                    "label": block.get("label", "TR Spam Bloğu"),
                }

        # 2. Overlay live Firestore spam_numbers
        country_ref = db.collection("countries").document(cc)
        for doc in country_ref.collection("spam_numbers").stream():
            data = doc.to_dict() or {}
            phone = (data.get("phoneNumber") or doc.id).strip()
            count = int(data.get("reportCount") or 1)
            cat = data.get("category") or "OTHER"
            lbl = (data.get("label") or "").strip()
            ts = data.get("lastReportedAt")
            ts_ms = int(ts.timestamp() * 1000) if hasattr(ts, "timestamp") else now_ms

            prev = spam_map.get(phone)
            final_count = max(prev["reportCount"], count) if prev else count
            spam_map[phone] = {
                "phoneNumber": phone,
                "category": cat,
                "reportCount": final_count,
                "label": lbl or (prev["label"] if prev else ""),
                "lastReportedAtMillis": ts_ms,
            }

        # 3. Overlay live Firestore prefix_blocks
        # If Firestore has prefix_blocks for TR, use Firestore as authoritative source of truth
        fs_prefixes = list(country_ref.collection("prefix_blocks").stream())
        if fs_prefixes:
            prefix_map = {}
            for doc in fs_prefixes:
                data = doc.to_dict() or {}
                raw_p = (data.get("prefix") or doc.id).strip().replace("*", "").replace("#", "")
                if len(raw_p) >= 4:
                    prefix_map[raw_p] = {
                        "prefix": raw_p,
                        "category": data.get("category") or "SCAM",
                        "label": (data.get("label") or f"{cc} Önek Bloğu").strip(),
                    }

        spam_list = sorted(spam_map.values(), key=lambda x: (-x["reportCount"], x["phoneNumber"]))
        prefix_list = sorted(prefix_map.values(), key=lambda x: x["prefix"])

        payload = {
            "countryCode": cc,
            "updatedAt": now_iso,
            "spamNumbers": spam_list,
            "prefixBlocks": prefix_list,
        }
        out_file = LISTS_DIR / f"{cc}.json"
        out_file.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

        # 4. Count reports created in the last 24h for Spark write-quota monitoring
        for rdoc in country_ref.collection("reports").stream():
            rdata = rdoc.to_dict() or {}
            rts = rdata.get("createdAt")
            if hasattr(rts, "timestamp") and int(rts.timestamp() * 1000) >= cutoff_ms:
                total_reports_24h += 1

        index_summary["countries"][cc] = {
            "spamCount": len(spam_list),
            "prefixCount": len(prefix_list),
        }
        print(f"[{cc}] wrote {len(spam_list)} spam numbers & {len(prefix_list)} prefix blocks")

    quota_pct = round((total_reports_24h / 10000.0) * 100, 1)
    quota_alert = total_reports_24h >= 7000
    index_summary["reportsLast24h"] = total_reports_24h
    index_summary["quotaPercent"] = quota_pct
    index_summary["quotaAlert"] = quota_alert

    (LISTS_DIR / "index.json").write_text(
        json.dumps(index_summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if quota_alert:
        print(f"QUOTA_ALERT=true (reportsLast24h={total_reports_24h}, percent={quota_pct}%)")
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            with open(github_output, "a", encoding="utf-8") as f:
                f.write(f"quota_alert=true\nreports_24h={total_reports_24h}\nquota_pct={quota_pct}\n")


if __name__ == "__main__":
    main()
