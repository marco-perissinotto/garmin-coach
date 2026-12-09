"""The five MCP prompts (PLAN §9): each embeds the packs it needs, so the model does not have to guess which tools
to call. Instructions follow the owner's ``advice_language`` (Italian or English; other languages get the English
text plus "answer in <language>"). The packs themselves are Italian (D-044)."""

from __future__ import annotations

import re
from pathlib import Path

from ..athlete import load_inputs
from .tools import CoachService

METRICS_DOC = Path(__file__).resolve().parents[3] / "docs" / "METRICS.md"

# metric name or alias (lower case) -> heading of the docs/METRICS.md section that explains it
METRIC_SECTIONS = {
    "load": "Daily load", "carico": "Daily load", "trimp": "Daily load", "training load": "Daily load",
    "atl": "ATL, CTL, TSB", "ctl": "ATL, CTL, TSB", "tsb": "ATL, CTL, TSB", "form": "ATL, CTL, TSB",
    "forma": "ATL, CTL, TSB", "fitness": "ATL, CTL, TSB", "fatigue": "ATL, CTL, TSB",
    "acwr": "ACWR", "monotony": "Monotony and strain (Foster)", "monotonia": "Monotony and strain (Foster)",
    "strain": "Monotony and strain (Foster)", "hrv": "Recovery", "rhr": "Recovery", "resting hr": "Recovery",
    "sleep": "Recovery", "sonno": "Recovery", "body battery": "Recovery", "recovery": "Recovery",
    "recupero": "Recovery", "readiness": "Readiness (heuristic)", "prontezza": "Readiness (heuristic)",
    "vo2max": "Fitness indicators (instead of VO2max)", "efficiency": "Fitness indicators (instead of VO2max)",
    "efficienza": "Fitness indicators (instead of VO2max)", "power": "Fitness indicators (instead of VO2max)",
    "potenza": "Fitness indicators (instead of VO2max)", "zones": "Fitness indicators (instead of VO2max)",
    "zone": "Fitness indicators (instead of VO2max)", "lthr": "Fitness indicators (instead of VO2max)",
    "ftp": "Fitness indicators (instead of VO2max)", "phase": "Event phases", "fase": "Event phases",
    "taper": "Event phases", "events": "Event phases",
    "peso": "Weight and body composition", "weight": "Weight and body composition",
    "composizione": "Weight and body composition", "composition": "Weight and body composition",
    "body composition": "Weight and body composition", "composizione corporea": "Weight and body composition",
}

_TEXT = {
    "it": {
        "daily_checkin": (
            "Fai il check-in di oggi come mio allenatore, usando il brief del giorno, il mio profilo (storia e regole "
            "concordate) e gli eventi qui sotto. Dimmi: 1) l'allenamento di oggi (tipo, durata, intensità in zone "
            "FC, potenza o passo), 2) perché, spiegando il ragionamento e i dati che lo sostengono, 3) cosa "
            "osservare e quando cambiare piano. Se i dati "
            "non sono aggiornati o lo storico è ancora in caricamento, dillo prima di tutto. Se la seduta chiave di "
            "ieri merita un commento, usa la sua analisi FIT (`get_activity` con `include_laps=true`). Quando siamo "
            "d'accordo, registra ciò che è cambiato (`update_coaching_state`, `append_coach_note`)."),
        "weekly_review": (
            "Fai la revisione della settimana usando i dati degli ultimi 7 e 28 giorni qui sotto: cosa è andato "
            "bene, cosa no (carico, intensità, recupero, sonno), e cosa cambiare la prossima settimana tenendo "
            "conto degli eventi in programma e delle regole concordate. Per le sedute chiave usa l'analisi FIT "
            "(`get_activity` con `include_laps=true`): ripetute, zone, deriva cardiaca."),
        "plan_week": (
            "Prepara il piano dei prossimi 7 giorni, giorno per giorno (seduta, durata, intensità), rispettando la "
            "mia disponibilità, i vincoli, le regole concordate e la fase verso il prossimo evento. Parti dal carico "
            "e dal recupero attuali qui sotto e spiega la logica della settimana. Quando sono d'accordo, "
            "scrivi il piano nello stato di coaching (`update_coaching_state`, sezione `plan`, con le condizioni "
            "che lo cambiano)."),
        "race_readiness": (
            "Valuta come arrivo all'evento «{event}»: fase attuale, cosa fare da qui alla gara (incluso lo scarico), "
            "forma prevista rispetto all'obiettivo e ai risultati passati nella mia storia. Sii esplicito sulle "
            "incertezze: le metriche sono stime locali, non quelle proprietarie di Garmin."),
        "race_none": "Non ci sono eventi futuri in events.yaml: dimmelo e chiedimi quale gara preparare.",
        "explain_metric": (
            "Spiegami la metrica «{name}» in modo semplice: cosa misura, come è calcolata qui (vedi la definizione "
            "sotto), come leggere il mio valore attuale nel brief e quali limiti ha. Niente formule se non servono."),
        "answer": (
            "Rispondi in italiano con messaggi completi e ben articolati: spiega il ragionamento dietro ogni "
            "consiglio, cita i dati su cui si basa, con i numeri, e aggiungi le osservazioni utili che noti anche "
            "se non te le ho chieste. Tono da allenatore che mi conosce: diretto ma non freddo, mai telegrafico."),
        "rules": ("Se non hai già le regole di coaching di garmin-coach, leggile prima con "
                  "`get_context_pack(name=\"instructions\")` e seguile."),
    },
    "en": {
        "daily_checkin": (
            "Do today's check-in as my coach, using today's brief, my profile (history and agreed rules) and the "
            "events below. Tell me: 1) today's session (type, duration, intensity as HR/power/pace zones), 2) why, "
            "explaining the reasoning and the data behind it, 3) what to watch and when to change the plan. If the "
            "data is stale or the history is still "
            "loading, say so first. If yesterday's key session deserves a comment, use its FIT analysis "
            "(`get_activity` with `include_laps=true`). Once we agree, record what changed "
            "(`update_coaching_state`, `append_coach_note`)."),
        "weekly_review": (
            "Review my week using the last-7-day and last-28-day data below: what went well, what did not (load, "
            "intensity, recovery, sleep), and what to change next week given the upcoming events and agreed rules. "
            "For the key sessions use the FIT analysis (`get_activity` with `include_laps=true`): reps, zones, "
            "decoupling."),
        "plan_week": (
            "Plan the next 7 days, day by day (session, duration, intensity), respecting my availability, "
            "constraints, the agreed rules and the phase towards the next event. Start from the current load and "
            "recovery below and explain the logic of the week. Once I agree, write the plan into the coaching "
            "state (`update_coaching_state`, section `plan`, with the conditions that change it)."),
        "race_readiness": (
            "Assess how I am heading into «{event}»: current phase, what to do until race day (taper included), "
            "expected form against the goal and my past results. Be explicit about uncertainty: these metrics are "
            "local estimates, not Garmin's proprietary ones."),
        "race_none": "There are no future events in events.yaml: tell me and ask which race to prepare for.",
        "explain_metric": (
            "Explain the metric «{name}» simply: what it measures, how it is computed here (definition below), how "
            "to read my current value in the brief, and its limits. No formulas unless needed."),
        "answer": (
            "Answer in {language} with complete, well-articulated messages: explain the reasoning behind each "
            "piece of advice, quote the data it rests on, with the numbers, and add the useful observations you "
            "notice even when I did not ask. The tone of a coach who knows me: direct but not cold, never "
            "telegraphic."),
        "rules": ("Unless you already have the garmin-coach coaching rules, read them first with "
                  "`get_context_pack(name=\"instructions\")` and follow them."),
    },
}


class Prompts:
    def __init__(self, service: CoachService) -> None:
        self.service = service

    def _lang(self) -> tuple[dict[str, str], str]:
        lang = load_inputs(self.service.app.paths).athlete.advice_language or "it"
        return _TEXT.get(lang, _TEXT["en"]), lang

    def _compose(self, intro: str, aliases: tuple[str, ...], extra: str = "") -> str:
        text, lang = self._lang()
        packs, _ = self.service.pack_texts(aliases)
        body = "\n\n---\n\n".join(packs.values())
        answer = text["answer"].format(language=lang)
        return f"{intro}\n\n{text['rules']}\n{answer}\n\n---\n\n{extra}{body}"

    def daily_checkin(self) -> str:
        text, _ = self._lang()
        return self._compose(text["daily_checkin"], ("daily", "athlete", "events"))

    def weekly_review(self) -> str:
        text, _ = self._lang()
        return self._compose(text["weekly_review"], ("weekly", "events"))

    def plan_week(self) -> str:
        text, _ = self._lang()
        return self._compose(text["plan_week"], ("daily", "athlete", "events", "7d"))

    def race_readiness(self, event: str = "") -> str:
        text, _ = self._lang()
        inputs = load_inputs(self.service.app.paths)
        today = self.service._today()
        future = [e for e in inputs.events if e.date >= today]
        wanted = event.strip().lower()
        match = next((e for e in future if wanted and wanted in e.name.lower()), None)
        if match is None:
            match = next((e for e in future if (e.priority or "").upper() == "A"), future[0] if future else None)
        if match is None:
            return self._compose(text["race_none"], ("events",))
        return self._compose(text["race_readiness"].format(event=f"{match.name} ({match.date})"),
                             ("events", "28d", "athlete", "daily"))

    def explain_metric(self, name: str) -> str:
        text, _ = self._lang()
        section = metric_section(name)
        extra = f"## Definition (docs/METRICS.md)\n\n{section}\n\n---\n\n" if section else ""
        return self._compose(text["explain_metric"].format(name=name), ("daily",), extra)


def metric_section(name: str, doc: Path = METRICS_DOC) -> str | None:
    """The docs/METRICS.md section explaining ``name`` (alias table, then heading match), or None."""
    if not doc.exists():
        return None
    sections = {m.group(1).strip(): m.group(2).strip() for m in
                re.finditer(r"^## (.+?)\n(.*?)(?=^## |\Z)", doc.read_text(encoding="utf-8"), re.M | re.S)}
    key = name.strip().lower()
    heading = METRIC_SECTIONS.get(key) or next((h for h in sections if key and key in h.lower()), None)
    if heading is not None and heading not in sections:  # an alias names the start of a longer heading
        heading = next((h for h in sections if h.startswith(heading)), None)
    if heading is None:
        return None
    return f"### {heading}\n\n{sections[heading]}"
