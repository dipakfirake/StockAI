"""
NLP Engine — Market Sentiment Analysis using VADER.
Phase 10: Extracts sentiment polarity from news headlines to augment ML models.
"""

from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
from backend.core.logging_config import get_logger

logger = get_logger(__name__)

class NLPEngineService:
    def __init__(self):
        self.analyzer = SentimentIntensityAnalyzer()
        
        # Add custom financial domain lexicons for better accuracy
        custom_lexicon = {
            "bullish": 2.0, "bearish": -2.0,
            "surge": 1.5, "plunge": -1.5,
            "rally": 1.5, "crash": -2.0,
            "upgrade": 1.0, "downgrade": -1.0,
            "outperform": 1.5, "underperform": -1.5,
            "beat": 1.0, "miss": -1.0,
            "dividend": 0.5, "buyback": 1.0,
            "profit": 1.0, "loss": -1.0,
            "default": -2.0, "bankruptcy": -3.0
        }
        self.analyzer.lexicon.update(custom_lexicon)

    _EVENT_PATTERNS = [
        ("AUDITOR_RESIGN", ("auditor resign", "auditor quit", "resignation of statutory auditor"), -0.55),
        ("SEBI_PENALTY", ("sebi penalty", "sebi order", "sebi ban", "regulatory penalty", "ed raid", "fraud"), -0.50),
        ("PROMOTER_SELL", ("promoter sell", "promoter offloads", "promoter stake sale", "pledge invoked"), -0.30),
        ("EARNINGS_MISS", ("profit drops", "profit falls", "q1 miss", "q2 miss", "q3 miss", "q4 miss", "net loss"), -0.35),
        ("EARNINGS_BEAT", ("profit jumps", "profit surges", "beats estimates", "record profit", "margin expands"), 0.35),
        ("ORDER_WIN", ("bags order", "wins order", "awarded contract", "order worth", "loa received"), 0.30),
        ("BUYBACK", ("share buyback", "tender offer buyback", "board approves buyback"), 0.25),
        ("MERGER", ("merger", "acquisition", "demerger", "strategic stake"), 0.15),
    ]

    @staticmethod
    def deduplicate_articles(articles: list[dict], jaccard_threshold: float = 0.70) -> tuple[list[dict], int]:
        """U-222: Collapse syndicated duplicate RSS headlines with Jaccard token similarity > 0.70."""
        kept: list[dict] = []
        seen_sets: list[set[str]] = []
        dropped = 0
        for art in articles or []:
            title = str(art.get("title") or "").lower()
            tokens = {w for w in "".join(ch if ch.isalnum() else " " for ch in title).split() if len(w) > 2}
            if not tokens:
                continue
            is_dup = False
            for prev in seen_sets:
                union = len(tokens | prev)
                if union > 0 and (len(tokens & prev) / union) >= jaccard_threshold:
                    is_dup = True
                    break
            if is_dup:
                dropped += 1
            else:
                seen_sets.append(tokens)
                kept.append(art)
        return kept, dropped

    def classify_headline_event(self, title: str) -> tuple[str | None, float]:
        """U-221: Map headline text to typed corporate event severity & polarity."""
        low = str(title or "").lower()
        for ev_type, keywords, weight in self._EVENT_PATTERNS:
            if any(kw in low for kw in keywords):
                return ev_type, weight
        return None, 0.0

    def analyze_headlines(self, articles: list[dict], events: dict = None) -> dict:
        """
        Analyze sentiment for a list of news articles with headline deduplication (`U-222`)
        and typed corporate event polarity weighting (`U-221`).
        """
        if not articles:
            return {
                "overall_sentiment": "NEUTRAL",
                "compound_score": 0.0,
                "scored_articles": [],
                "detected_events": [],
                "dedup_dropped": 0,
            }

        unique_articles, dedup_dropped = self.deduplicate_articles(articles)
        if not unique_articles:
            unique_articles = articles

        scored_articles = []
        total_compound = 0.0
        detected_events: list[dict] = []
        event_adj = 0.0

        for article in unique_articles:
            text = article.get("title", "")
            scores = self.analyzer.polarity_scores(text)
            compound = scores["compound"]
            ev_type, ev_weight = self.classify_headline_event(text)
            if ev_type:
                detected_events.append({"event_type": ev_type, "weight": ev_weight, "title": text[:120]})
                event_adj += ev_weight
            total_compound += compound
            
            if compound >= 0.05:
                label = "POSITIVE"
            elif compound <= -0.05:
                label = "NEGATIVE"
            else:
                label = "NEUTRAL"
                
            scored_articles.append({
                **article,
                "sentiment_score": round(compound, 3),
                "sentiment_label": label,
                **({"event_type": ev_type} if ev_type else {}),
            })

        avg_compound = total_compound / max(1, len(unique_articles))
        if detected_events:
            avg_compound = float(max(-1.0, min(1.0, avg_compound + max(-0.5, min(0.5, event_adj / max(1, len(detected_events)))))))
        
        # Overlay Corporate Event Sentiment
        if events:
            if events.get("dividends"):
                avg_compound = min(1.0, avg_compound + 0.15)
            
            if events.get("earnings_date"):
                try:
                    from datetime import datetime, timezone
                    edate = datetime.fromisoformat(events["earnings_date"][:10]).replace(tzinfo=timezone.utc)
                    if 0 < (edate - datetime.now(timezone.utc)).days <= 14:
                        avg_compound *= 0.8
                except Exception:
                    pass

        if avg_compound >= 0.05:
            overall = "POSITIVE"
        elif avg_compound <= -0.05:
            overall = "NEGATIVE"
        else:
            overall = "NEUTRAL"

        return {
            "overall_sentiment": overall,
            "compound_score": round(avg_compound, 3),
            "scored_articles": scored_articles,
            "detected_events": detected_events,
            "dedup_dropped": dedup_dropped,
        }

nlp_engine_service = NLPEngineService()
