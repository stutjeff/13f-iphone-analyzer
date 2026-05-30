
import re
import time
import requests
import pandas as pd
import streamlit as st
import xml.etree.ElementTree as ET

# =========================
# 13F iPhone Analyzer - 3Q Version
# =========================
# Replace this with your real email before deploying.
SEC_USER_AGENT = "13F-iPhone-Analyzer/1.1 stutjeff@gmail.com"

HEADERS = {
    "User-Agent": SEC_USER_AGENT,
    "Accept-Encoding": "gzip, deflate",
    "Host": "data.sec.gov",
}

ARCHIVE_HEADERS = {
    "User-Agent": SEC_USER_AGENT,
    "Accept-Encoding": "gzip, deflate",
}

REQUEST_DELAY_SEC = 0.12


def sec_get_json(url: str) -> dict:
    time.sleep(REQUEST_DELAY_SEC)
    headers = ARCHIVE_HEADERS if "Archives" in url or "sec.gov/files" in url else HEADERS
    r = requests.get(url, headers=headers, timeout=30)
    r.raise_for_status()
    return r.json()


def sec_get_text(url: str) -> str:
    time.sleep(REQUEST_DELAY_SEC)
    headers = ARCHIVE_HEADERS if "Archives" in url or "sec.gov/files" in url else HEADERS
    r = requests.get(url, headers=headers, timeout=30)
    r.raise_for_status()
    return r.text


def normalize_cik(cik_or_text: str) -> str:
    digits = re.sub(r"\D", "", cik_or_text or "")
    if not digits:
        return ""
    return digits.zfill(10)


@st.cache_data(ttl=24 * 60 * 60)
def load_company_tickers() -> pd.DataFrame:
    url = "https://www.sec.gov/files/company_tickers.json"
    raw = sec_get_json(url)
    rows = []
    for _, item in raw.items():
        rows.append({
            "cik": str(item.get("cik_str", "")).zfill(10),
            "ticker": item.get("ticker", ""),
            "title": item.get("title", ""),
        })
    return pd.DataFrame(rows)


@st.cache_data(ttl=60 * 60)
def get_submissions(cik10: str) -> dict:
    return sec_get_json(f"https://data.sec.gov/submissions/CIK{cik10}.json")


def list_13f_filings(submissions: dict) -> pd.DataFrame:
    recent = submissions.get("filings", {}).get("recent", {})
    if not recent:
        return pd.DataFrame()

    df = pd.DataFrame(recent)
    if df.empty or "form" not in df.columns:
        return pd.DataFrame()

    mask = df["form"].isin(["13F-HR", "13F-HR/A"])
    df = df.loc[mask].copy()
    if df.empty:
        return pd.DataFrame()

    cols = ["accessionNumber", "form", "filingDate", "reportDate", "primaryDocument"]
    cols = [c for c in cols if c in df.columns]
    df = df[cols].sort_values("filingDate", ascending=False).reset_index(drop=True)

    # Keep only one filing per reportDate, preferring amended filing if it appears newer.
    # This avoids accidentally comparing original and amended filing of the same quarter.
    df = df.sort_values(["reportDate", "filingDate"], ascending=[False, False])
    df = df.drop_duplicates(subset=["reportDate"], keep="first")
    df = df.sort_values("reportDate", ascending=False).reset_index(drop=True)

    return df


def archive_base_url(cik10: str, accession: str) -> str:
    cik_plain = str(int(cik10))
    acc_no_dash = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{cik_plain}/{acc_no_dash}"


def guess_info_table_url(cik10: str, accession: str, primary_document: str | None = None) -> str:
    base = archive_base_url(cik10, accession)
    index_url = f"{base}/index.json"
    index = sec_get_json(index_url)
    items = index.get("directory", {}).get("item", [])

    xml_candidates = []
    for item in items:
        name = item.get("name", "")
        lower = name.lower()
        if lower.endswith(".xml") and "xsl" not in lower:
            score = 0
            if "infotable" in lower or "info_table" in lower or "form13f" in lower:
                score += 10
            if "13f" in lower:
                score += 3
            if "primary" not in lower:
                score += 1
            xml_candidates.append((score, name))

    if not xml_candidates:
        if primary_document:
            return f"{base}/{primary_document}"
        raise RuntimeError("找不到 13F information table XML。")

    xml_candidates.sort(reverse=True)
    return f"{base}/{xml_candidates[0][1]}"


def strip_ns(tag: str) -> str:
    return tag.split("}")[-1] if "}" in tag else tag


def child_text(elem: ET.Element, child_name: str, default: str = "") -> str:
    for child in list(elem):
        if strip_ns(child.tag) == child_name:
            return (child.text or "").strip()
    return default


def nested_text(elem: ET.Element, parent_name: str, child_name: str, default: str = "") -> str:
    for child in list(elem):
        if strip_ns(child.tag) == parent_name:
            return child_text(child, child_name, default)
    return default


def parse_number(x, multiplier=1.0):
    try:
        if x is None or str(x).strip() == "":
            return 0.0
        return float(str(x).replace(",", "").strip()) * multiplier
    except Exception:
        return 0.0


@st.cache_data(ttl=60 * 60)
def parse_13f_xml(xml_url: str) -> pd.DataFrame:
    xml_text = sec_get_text(xml_url)
    root = ET.fromstring(xml_text.encode("utf-8"))

    rows = []
    for info in root.iter():
        if strip_ns(info.tag) != "infoTable":
            continue

        value_thousand = parse_number(child_text(info, "value"))
        shares = parse_number(nested_text(info, "shrsOrPrnAmt", "sshPrnamt"))

        rows.append({
            "issuer": child_text(info, "nameOfIssuer"),
            "class": child_text(info, "titleOfClass"),
            "cusip": child_text(info, "cusip"),
            "put_call": child_text(info, "putCall"),
            "share_type": nested_text(info, "shrsOrPrnAmt", "sshPrnamtType"),
            "market_value_usd": value_thousand * 1000,
            "shares_or_principal": shares,
            "investment_discretion": child_text(info, "investmentDiscretion"),
        })

    df = pd.DataFrame(rows)
    if df.empty:
        return df

    group_cols = ["issuer", "class", "cusip", "put_call", "share_type"]
    df = (
        df.groupby(group_cols, dropna=False, as_index=False)
          .agg({
              "market_value_usd": "sum",
              "shares_or_principal": "sum",
              "investment_discretion": "first",
          })
    )

    total = df["market_value_usd"].sum()
    df["weight_pct"] = df["market_value_usd"] / total * 100 if total else 0
    return df.sort_values("market_value_usd", ascending=False).reset_index(drop=True)


def add_period_suffix(df: pd.DataFrame, suffix: str) -> pd.DataFrame:
    key_cols = ["cusip", "put_call", "share_type"]
    meta_cols = ["issuer", "class"]
    out = df[key_cols + meta_cols + ["market_value_usd", "shares_or_principal", "weight_pct"]].copy()
    out = out.rename(columns={
        "issuer": f"issuer_{suffix}",
        "class": f"class_{suffix}",
        "market_value_usd": f"value_{suffix}",
        "shares_or_principal": f"shares_{suffix}",
        "weight_pct": f"weight_{suffix}",
    })
    return out


def compare_three_periods(q0: pd.DataFrame, q1: pd.DataFrame, q2: pd.DataFrame, labels: list[str]) -> pd.DataFrame:
    # labels: [current, previous, two_quarters_ago]
    a = add_period_suffix(q0, "q0")
    b = add_period_suffix(q1, "q1")
    c = add_period_suffix(q2, "q2")

    key = ["cusip", "put_call", "share_type"]
    merged = a.merge(b, on=key, how="outer").merge(c, on=key, how="outer")

    for col in ["issuer_q0", "issuer_q1", "issuer_q2", "class_q0", "class_q1", "class_q2"]:
        if col not in merged.columns:
            merged[col] = ""

    merged["issuer"] = merged["issuer_q0"].fillna("").where(merged["issuer_q0"].fillna("") != "", merged["issuer_q1"].fillna(""))
    merged["issuer"] = merged["issuer"].where(merged["issuer"] != "", merged["issuer_q2"].fillna(""))
    merged["class"] = merged["class_q0"].fillna("").where(merged["class_q0"].fillna("") != "", merged["class_q1"].fillna(""))
    merged["class"] = merged["class"].where(merged["class"] != "", merged["class_q2"].fillna(""))

    numeric_cols = [
        "value_q0", "value_q1", "value_q2",
        "shares_q0", "shares_q1", "shares_q2",
        "weight_q0", "weight_q1", "weight_q2",
    ]
    for col in numeric_cols:
        if col not in merged.columns:
            merged[col] = 0
        merged[col] = merged[col].fillna(0)

    merged["share_change_q0_vs_q1"] = merged["shares_q0"] - merged["shares_q1"]
    merged["share_change_q1_vs_q2"] = merged["shares_q1"] - merged["shares_q2"]
    merged["value_change_q0_vs_q1"] = merged["value_q0"] - merged["value_q1"]
    merged["value_change_q1_vs_q2"] = merged["value_q1"] - merged["value_q2"]
    merged["weight_change_q0_vs_q1"] = merged["weight_q0"] - merged["weight_q1"]
    merged["weight_change_q1_vs_q2"] = merged["weight_q1"] - merged["weight_q2"]

    def pct_change(now, old):
        if old == 0:
            return None
        return (now - old) / old * 100

    merged["share_change_pct_q0_vs_q1"] = merged.apply(lambda r: pct_change(r["shares_q0"], r["shares_q1"]), axis=1)
    merged["share_change_pct_q1_vs_q2"] = merged.apply(lambda r: pct_change(r["shares_q1"], r["shares_q2"]), axis=1)

    def trend(row):
        s0, s1, s2 = row["shares_q0"], row["shares_q1"], row["shares_q2"]
        if s2 == 0 and s1 == 0 and s0 > 0:
            return "本期新進"
        if s2 == 0 and s1 > 0 and s0 > s1:
            return "新進後續加碼"
        if s2 > 0 and s1 == 0 and s0 == 0:
            return "已清倉兩期"
        if s2 > 0 and s1 > 0 and s0 == 0:
            return "本期清倉"
        if s0 > s1 > s2:
            return "連續加碼"
        if s0 < s1 < s2 and s0 > 0:
            return "連續減碼"
        if s0 == s1 == s2 and s0 > 0:
            return "股數不變"
        if s0 > s1 and s1 <= s2:
            return "本期轉加碼"
        if s0 < s1 and s1 >= s2 and s0 > 0:
            return "本期轉減碼"
        if s0 > 0 and s1 > 0 and s2 == 0:
            return "近兩期持有"
        return "其他"

    merged["trend"] = merged.apply(trend, axis=1)

    ordered_cols = [
        "trend", "issuer", "class", "cusip", "put_call", "share_type",
        "shares_q0", "shares_q1", "shares_q2",
        "share_change_q0_vs_q1", "share_change_pct_q0_vs_q1",
        "share_change_q1_vs_q2", "share_change_pct_q1_vs_q2",
        "value_q0", "value_q1", "value_q2",
        "value_change_q0_vs_q1", "value_change_q1_vs_q2",
        "weight_q0", "weight_q1", "weight_q2",
        "weight_change_q0_vs_q1", "weight_change_q1_vs_q2",
    ]
    return merged[ordered_cols].sort_values(["value_q0", "value_change_q0_vs_q1"], ascending=False).reset_index(drop=True)


def usd_fmt(x):
    try:
        return f"${x:,.0f}"
    except Exception:
        return x


def pct_fmt(x):
    try:
        if pd.isna(x):
            return ""
        return f"{x:,.2f}%"
    except Exception:
        return x


def main():
    st.set_page_config(page_title="13F iPhone Analyzer 3Q", layout="wide")
    st.title("13F 分析工具：三期比較版")
    st.caption("iPhone 可用：部署成網頁後，用 Safari 開啟即可。資料來源：SEC EDGAR。")

    with st.sidebar:
        st.header("設定")
        st.warning("部署前請把 app.py 裡的 SEC_USER_AGENT 改成你的 email。", icon="⚠️")

        preset = st.selectbox(
            "常用 CIK",
            [
                ("手動輸入", ""),
                ("Berkshire Hathaway / 巴菲特", "0001067983"),
                ("Scion Asset Management / Michael Burry", "0001649339"),
                ("Pershing Square / Bill Ackman", "0001336528"),
                ("Tiger Global Management", "0001167483"),
                ("Bridgewater Associates", "0001350694"),
                ("Duquesne Family Office / Stanley Druckenmiller", "0001536411"),
            ],
            format_func=lambda x: x[0],
        )

        query = st.text_input("輸入 CIK 或公司/基金名稱", value=preset[1])
        max_rows = st.slider("表格顯示筆數", min_value=10, max_value=500, value=100, step=10)

    cik10 = ""
    if query:
        raw_digits = re.sub(r"\D", "", query)
        maybe_cik = normalize_cik(query)
        if maybe_cik and len(raw_digits) >= 4:
            cik10 = maybe_cik
        else:
            try:
                tickers = load_company_tickers()
                matches = tickers[tickers["title"].str.contains(query, case=False, na=False)].head(20)
                if not matches.empty:
                    st.subheader("搜尋結果")
                    choice = st.selectbox(
                        "符合的公司/管理人",
                        matches.to_dict("records"),
                        format_func=lambda r: f'{r["title"]} | {r["ticker"]} | CIK {r["cik"]}',
                    )
                    cik10 = choice["cik"]
            except Exception as e:
                st.error(f"公司名稱搜尋失敗，建議直接輸入 CIK：{e}")

    if not cik10:
        st.info("請輸入 13F 管理人的 CIK。CIK 最準，名稱搜尋只是輔助。")
        st.stop()

    try:
        submissions = get_submissions(cik10)
        manager_name = submissions.get("name", "")
        filings = list_13f_filings(submissions)
    except Exception as e:
        st.error(f"讀取 SEC submissions 失敗：{e}")
        st.stop()

    st.subheader(f"{manager_name} ｜ CIK {cik10}")

    if len(filings) < 3:
        st.error("這個管理人可用的 13F 期數少於三期，無法做三期比較。")
        if not filings.empty:
            st.dataframe(filings, use_container_width=True, hide_index=True)
        st.stop()

    current_idx = st.selectbox(
        "選擇本期，系統會自動比較前兩期",
        list(range(0, len(filings) - 2)),
        index=0,
        format_func=lambda i: f'{filings.loc[i, "filingDate"]}｜{filings.loc[i, "form"]}｜Report {filings.loc[i, "reportDate"]}',
    )

    selected = filings.iloc[[current_idx, current_idx + 1, current_idx + 2]].copy().reset_index(drop=True)
    labels = selected["reportDate"].tolist()

    st.markdown("### 比較期數")
    st.dataframe(selected[["form", "filingDate", "reportDate", "accessionNumber"]], use_container_width=True, hide_index=True)

    try:
        urls = []
        dfs = []
        for _, row in selected.iterrows():
            url = guess_info_table_url(cik10, row["accessionNumber"], row.get("primaryDocument"))
            urls.append(url)
            dfs.append(parse_13f_xml(url))
    except Exception as e:
        st.error(f"解析 13F 失敗：{e}")
        st.stop()

    q0, q1, q2 = dfs

    total0, total1, total2 = q0["market_value_usd"].sum(), q1["market_value_usd"].sum(), q2["market_value_usd"].sum()
    top10_0 = q0.head(10)["weight_pct"].sum()
    top10_1 = q1.head(10)["weight_pct"].sum()
    top10_2 = q2.head(10)["weight_pct"].sum()

    st.markdown("### 三期總覽")
    overview = pd.DataFrame({
        "reportDate": labels,
        "total_value_usd": [total0, total1, total2],
        "holding_count": [len(q0), len(q1), len(q2)],
        "top10_weight_pct": [top10_0, top10_1, top10_2],
    })
    st.dataframe(
        overview.style.format({
            "total_value_usd": "${:,.0f}",
            "holding_count": "{:,.0f}",
            "top10_weight_pct": "{:.2f}%",
        }),
        use_container_width=True,
        hide_index=True
    )

    comp = compare_three_periods(q0, q1, q2, labels)

    st.markdown("### 三期持股變化")
    st.caption("重點看 shares 變化；value 是期末市值，會受股價漲跌影響。")

    trend_options = [
        "連續加碼", "連續減碼", "本期新進", "新進後續加碼", "本期清倉",
        "本期轉加碼", "本期轉減碼", "股數不變", "近兩期持有", "已清倉兩期", "其他"
    ]
    selected_trends = st.multiselect("篩選趨勢", trend_options, default=["連續加碼", "本期新進", "新進後續加碼", "本期轉加碼", "本期清倉"])
    view = comp[comp["trend"].isin(selected_trends)].copy() if selected_trends else comp.copy()

    rename_map = {
        "shares_q0": f"shares_{labels[0]}",
        "shares_q1": f"shares_{labels[1]}",
        "shares_q2": f"shares_{labels[2]}",
        "value_q0": f"value_{labels[0]}",
        "value_q1": f"value_{labels[1]}",
        "value_q2": f"value_{labels[2]}",
        "weight_q0": f"weight_{labels[0]}",
        "weight_q1": f"weight_{labels[1]}",
        "weight_q2": f"weight_{labels[2]}",
    }

    display = view.rename(columns=rename_map)

    st.dataframe(
        display.head(max_rows).style.format({
            f"shares_{labels[0]}": "{:,.0f}",
            f"shares_{labels[1]}": "{:,.0f}",
            f"shares_{labels[2]}": "{:,.0f}",
            "share_change_q0_vs_q1": "{:,.0f}",
            "share_change_pct_q0_vs_q1": "{:.2f}%",
            "share_change_q1_vs_q2": "{:,.0f}",
            "share_change_pct_q1_vs_q2": "{:.2f}%",
            f"value_{labels[0]}": "${:,.0f}",
            f"value_{labels[1]}": "${:,.0f}",
            f"value_{labels[2]}": "${:,.0f}",
            "value_change_q0_vs_q1": "${:,.0f}",
            "value_change_q1_vs_q2": "${:,.0f}",
            f"weight_{labels[0]}": "{:.2f}%",
            f"weight_{labels[1]}": "{:.2f}%",
            f"weight_{labels[2]}": "{:.2f}%",
            "weight_change_q0_vs_q1": "{:.2f}%",
            "weight_change_q1_vs_q2": "{:.2f}%",
        }),
        use_container_width=True,
        hide_index=True
    )

    csv_comp = comp.rename(columns=rename_map).to_csv(index=False).encode("utf-8-sig")
    st.download_button(
        "下載三期比較 CSV",
        csv_comp,
        file_name=f"13f_3q_compare_{manager_name}_{labels[0]}_{labels[1]}_{labels[2]}.csv",
        mime="text/csv",
    )

    st.markdown("### 本期前十大持股")
    st.dataframe(
        q0.head(10)[["issuer", "class", "cusip", "market_value_usd", "shares_or_principal", "weight_pct", "put_call"]]
        .style.format({
            "market_value_usd": "${:,.0f}",
            "shares_or_principal": "{:,.0f}",
            "weight_pct": "{:.2f}%",
        }),
        use_container_width=True,
        hide_index=True
    )

    csv_current = q0.to_csv(index=False).encode("utf-8-sig")
    st.download_button(
        "下載本期持股 CSV",
        csv_current,
        file_name=f"13f_current_{manager_name}_{labels[0]}.csv",
        mime="text/csv",
    )

    with st.expander("資料來源 URL"):
        for label, url in zip(labels, urls):
            st.write(f"{label} XML：", url)

    st.caption("13F 有延遲，也不是完整投資組合。它適合找研究題目，不適合當即時買賣訊號。")


if __name__ == "__main__":
    main()
