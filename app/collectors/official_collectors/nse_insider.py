"""NSE insider-trading (PIT) & promoter-pledge collector.

NSE publishes SEBI Prohibition-of-Insider-Trading (PIT) disclosures after close:
promoter/designated-person acquisitions, disposals, and pledge/encumbrance
events. These are authoritative, stock-specific next-day catalysts — promoter
buying is a confidence signal, promoter selling and fresh pledges are risks.
Each row carries its NSE symbol and a synthesized headline the downstream
ShareholdingAnalyzer recognises.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import List, Optional

import pytz

from app.collectors.base_collector import BaseCollector, CollectedArticle
from app.collectors.official_collectors.nse_session import fetch_nse_json
from app.processors.filing_catalyst import BEARISH, BULLISH, NEUTRAL

logger = logging.getLogger("newsedge.collectors.nse_insider")

_IST = pytz.timezone("Asia/Kolkata")
_WARMUP = ("/companies-listing/corporate-filings-insider-trading",)
_PIT_URL = "https://www.nseindia.com/api/corporates-pit?index=equities&from_date={frm}&to_date={to}"
_SAST_WARMUP = ("/companies-listing/corporate-filings-substantial-acquisitions",)
_SAST_URL = "https://www.nseindia.com/api/corporate-sast-reg29?index=equities&from_date={frm}&to_date={to}"

_NOTABLE_VALUE_CR = 10.0


def classify_insider(person_category: str, txn_type: str, value_cr: float):
    """Classify a PIT disclosure. Returns (direction, category, impact, is_material, label)."""
    pc = (person_category or "").lower()
    tt = (txn_type or "").lower()
    is_promoter = "promoter" in pc

    if any(k in tt for k in ("pledge", "encumber", "invoke")):
        return BEARISH, "PROMOTER_ACTIVITY", 70.0, is_promoter, "pledge_created"
    if any(k in tt for k in ("revoke", "release")):
        return BULLISH, "PROMOTER_ACTIVITY", 56.0, False, "pledge_released"
    if any(k in tt for k in ("sale", "sell", "disposal", "dispose")):
        material = is_promoter or value_cr >= _NOTABLE_VALUE_CR
        return BEARISH, "PROMOTER_ACTIVITY", 64.0, material, "insider_sale"
    if any(k in tt for k in ("purchase", "buy", "acqui")):
        material = is_promoter or value_cr >= _NOTABLE_VALUE_CR
        return BULLISH, "PROMOTER_ACTIVITY", 62.0, material, "insider_buy"
    return NEUTRAL, "SHAREHOLDING_CHANGE", 45.0, False, "other"


class NSEInsiderCollector(BaseCollector):
    """Collector for NSE insider-trading (PIT) and promoter-pledge disclosures."""

    def __init__(
        self,
        source_name: str = "NSE Insider Trading",
        enabled: bool = True,
        credibility_score: float = 1.0,
        timeout_seconds: int = 15,
    ):
        super().__init__(
            source_name=source_name,
            source_url="https://www.nseindia.com/companies-listing/corporate-filings-insider-trading",
            enabled=enabled,
            credibility_score=credibility_score,
        )
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def _field(item: dict, *keys: str) -> str:
        for k in keys:
            v = item.get(k)
            if v not in (None, ""):
                return str(v).strip()
        return ""

    @staticmethod
    def _num(item: dict, *keys: str) -> float:
        for k in keys:
            v = item.get(k)
            if v not in (None, ""):
                try:
                    return float(str(v).replace(",", ""))
                except ValueError:
                    continue
        return 0.0

    def _row_to_article(self, item: dict) -> Optional[CollectedArticle]:
        symbol = self._field(item, "symbol", "Symbol").upper()
        if not symbol:
            return None
        name = self._field(item, "company", "companyName") or symbol
        acq = self._field(item, "acqName", "name", "personName") or "Insider"
        pcat = self._field(item, "personCategory", "category")
        txn = self._field(item, "tdpTransactionType", "transactionType", "acqMode", "secType")
        qty = self._num(item, "secAcq", "securitiesVal", "noOfSecurities", "secVal")
        value_cr = round(self._num(item, "secVal", "totalValue") / 1e7, 2)

        direction, category, impact, is_material, label = classify_insider(pcat, txn, value_cr)

        pcat_str = pcat or "Insider"
        val_str = f", ₹{value_cr:,.1f} Cr" if value_cr else ""
        if label == "pledge_created":
            action = "promoter pledge created" if "promoter" in pcat.lower() else "pledge created"
        elif label == "pledge_released":
            action = "pledge released"
        else:
            action = txn or "transaction"
        headline = f"{symbol} ({name}): {pcat_str} {acq} — {action}{val_str} [insider disclosure]"

        catalyst = {
            "news_category": category,
            "direction": direction,
            "impact_hint": impact,
            "confidence": 88.0,
            "is_material": is_material,
            "summary": headline,
            "matched_rule": f"insider_{label}",
            "order_value_cr": None, "profit_growth_pct": None,
            "revenue_growth_pct": None, "penalty_amount_cr": None, "tags": ["insider", label],
        }

        return CollectedArticle(
            headline=headline,
            article_url=f"https://www.nseindia.com/get-quotes/equity?symbol={symbol}",
            source_name=self.source_name,
            published_at=datetime.now(timezone.utc),
            raw_content=headline,
            extracted_text=headline,
            company_mentions=[symbol, name],
            credibility_score=self.credibility_score,
            authoritative_symbol=symbol,
            filing_catalyst=catalyst,
        )

    def _sast_row_to_article(self, item: dict) -> Optional[CollectedArticle]:
        """Convert a SEBI SAST Reg 29 disclosure row to a CollectedArticle."""
        symbol = self._field(item, "symbol", "Symbol").upper()
        if not symbol:
            return None
        name = self._field(item, "company", "companyName") or symbol
        acq = self._field(item, "acquirerName") or "Acquirer"
        is_promoter = self._field(item, "promoterType").upper() == "Y"
        pcat = "Promoter" if is_promoter else "Substantial Shareholder"
        txn = self._field(item, "acqSaleType") or "transaction"

        pct_change = self._num(item, "totSaleShare", "totAcqShare", "totSaleDiluted", "totAcqDiluted")
        shares = self._num(item, "noOfShareSale", "noOfShareAcq")

        direction, category, impact, is_material, label = classify_insider(pcat, txn, 0.0)
        # Non-promoter SAST filings are still material if stake change >= 0.5%
        if not is_material and pct_change >= 0.5 and label in ("insider_buy", "insider_sale"):
            is_material = True

        pct_str = f" ({pct_change:.2f}% equity)" if pct_change else ""
        shares_str = f", {int(shares):,} shares" if shares else ""
        headline = f"{symbol} ({name}): {pcat} {acq} — {txn}{shares_str}{pct_str} [SAST Reg29]"

        catalyst = {
            "news_category": category,
            "direction": direction,
            "impact_hint": impact,
            "confidence": 88.0,
            "is_material": is_material,
            "summary": headline,
            "matched_rule": f"sast_{label}",
            "order_value_cr": None, "profit_growth_pct": None,
            "revenue_growth_pct": None, "penalty_amount_cr": None, "tags": ["insider", "sast", label],
        }

        attach_url = self._field(item, "attachement", "attachment")
        article_url = attach_url or f"https://www.nseindia.com/get-quotes/equity?symbol={symbol}"

        return CollectedArticle(
            headline=headline,
            article_url=article_url,
            source_name=self.source_name,
            published_at=datetime.now(timezone.utc),
            raw_content=headline,
            extracted_text=headline,
            company_mentions=[symbol, name],
            credibility_score=self.credibility_score,
            authoritative_symbol=symbol,
            filing_catalyst=catalyst,
        )

    @staticmethod
    def _extract_rows(data) -> Optional[list]:
        if data is None:
            return None
        if isinstance(data, dict):
            rows = data.get("data")
            return rows if isinstance(rows, list) else []
        return data if isinstance(data, list) else None

    def collect(self, since: datetime, until: datetime) -> List[CollectedArticle]:
        if not self.enabled:
            return []
        logger.info("Collecting NSE insider-trading / SAST / pledge disclosures...")
        frm = since.astimezone(_IST).strftime("%d-%m-%Y")
        to = until.astimezone(_IST).strftime("%d-%m-%Y")

        pit_data = fetch_nse_json(_PIT_URL.format(frm=frm, to=to), warmup_paths=_WARMUP, timeout=self.timeout_seconds)
        sast_data = fetch_nse_json(_SAST_URL.format(frm=frm, to=to), warmup_paths=_SAST_WARMUP, timeout=self.timeout_seconds)

        pit_rows = self._extract_rows(pit_data)
        sast_rows = self._extract_rows(sast_data)

        if pit_rows is None and sast_rows is None:
            logger.warning("NSE Insider Trading / SAST fetch failed for both endpoints.")
            return []

        articles: List[CollectedArticle] = []
        seen_headlines: set[str] = set()

        for item in (pit_rows or []):
            try:
                art = self._row_to_article(item)
                if art and (art.filing_catalyst or {}).get("is_material") and art.headline not in seen_headlines:
                    seen_headlines.add(art.headline)
                    articles.append(art)
            except Exception as exc:
                logger.debug("Skipping malformed PIT row: %s", exc)

        for item in (sast_rows or []):
            try:
                art = self._sast_row_to_article(item)
                if art and (art.filing_catalyst or {}).get("is_material") and art.headline not in seen_headlines:
                    seen_headlines.add(art.headline)
                    articles.append(art)
            except Exception as exc:
                logger.debug("Skipping malformed SAST row: %s", exc)

        logger.info(
            "NSE Insider Trading: %d material disclosures (PIT rows=%d, SAST rows=%d).",
            len(articles),
            len(pit_rows or []),
            len(sast_rows or []),
        )
        return articles
