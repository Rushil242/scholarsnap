"""Vocabulary: Indian states/UTs with aliases and cities, course levels and streams."""

from __future__ import annotations

import re

STATES: dict[str, list[str]] = {
    "Andhra Pradesh": ["andhra", "ap", "vizag", "visakhapatnam", "vijayawada", "guntur", "tirupati", "nellore"],
    "Arunachal Pradesh": ["arunachal", "itanagar"],
    "Assam": ["guwahati", "dibrugarh", "silchar"],
    "Bihar": ["patna", "gaya", "muzaffarpur", "bhagalpur"],
    "Chhattisgarh": ["chattisgarh", "raipur", "bilaspur", "bhilai"],
    "Goa": ["panaji", "margao"],
    "Gujarat": ["ahmedabad", "surat", "vadodara", "baroda", "rajkot", "gandhinagar"],
    "Haryana": ["gurgaon", "gurugram", "faridabad", "rohtak", "panipat", "hisar"],
    "Himachal Pradesh": ["himachal", "hp", "shimla", "mandi", "dharamshala"],
    "Jharkhand": ["ranchi", "jamshedpur", "dhanbad", "bokaro"],
    "Karnataka": ["ka", "bangalore", "bengaluru", "mysore", "mysuru", "mangalore", "mangaluru", "hubli",
                  "hubballi", "dharwad", "belgaum", "belagavi", "kalaburagi", "gulbarga", "davanagere",
                  "shimoga", "shivamogga", "tumkur", "tumakuru", "udupi", "ballari", "bellary", "vijayapura"],
    "Kerala": ["kochi", "cochin", "trivandrum", "thiruvananthapuram", "kozhikode", "calicut", "thrissur"],
    "Madhya Pradesh": ["mp", "bhopal", "indore", "gwalior", "jabalpur", "ujjain"],
    "Maharashtra": ["mumbai", "bombay", "pune", "nagpur", "nashik", "aurangabad", "thane", "kolhapur", "solapur"],
    "Manipur": ["imphal"],
    "Meghalaya": ["shillong"],
    "Mizoram": ["aizawl"],
    "Nagaland": ["kohima", "dimapur"],
    "Odisha": ["orissa", "bhubaneswar", "cuttack", "rourkela", "puri"],
    "Punjab": ["ludhiana", "amritsar", "jalandhar", "patiala", "mohali"],
    "Rajasthan": ["jaipur", "jodhpur", "udaipur", "kota", "ajmer", "bikaner"],
    "Sikkim": ["gangtok"],
    "Tamil Nadu": ["tn", "chennai", "madras", "coimbatore", "madurai", "trichy", "tiruchirappalli", "salem", "vellore"],
    "Telangana": ["hyderabad", "secunderabad", "warangal", "karimnagar", "nizamabad"],
    "Tripura": ["agartala"],
    "Uttar Pradesh": ["up", "lucknow", "kanpur", "noida", "ghaziabad", "agra", "varanasi", "prayagraj",
                      "allahabad", "meerut", "gorakhpur", "bareilly", "aligarh"],
    "Uttarakhand": ["uttaranchal", "uk", "dehradun", "haridwar", "roorkee", "haldwani", "nainital"],
    "West Bengal": ["wb", "bengal", "kolkata", "calcutta", "howrah", "durgapur", "siliguri", "asansol"],
    "Andaman and Nicobar Islands": ["andaman", "port blair"],
    "Chandigarh": [],
    "Dadra and Nagar Haveli and Daman and Diu": ["daman", "diu", "dadra", "silvassa", "dnhdd", "dnh&dd"],
    "Delhi": ["new delhi", "ncr", "nct of delhi"],
    "Jammu and Kashmir": ["j&k", "jammu", "kashmir", "srinagar", "jk"],
    "Ladakh": ["leh", "kargil"],
    "Lakshadweep": [],
    "Puducherry": ["pondicherry", "pondy"],
}

NORTH_EAST = ["Arunachal Pradesh", "Assam", "Manipur", "Meghalaya", "Mizoram", "Nagaland", "Sikkim", "Tripura"]

# Short aliases ("up", "ap", "ka") are only trusted as whole words in profile text,
# and never when scanning eligibility text (too ambiguous there).
_SHORT_ALIASES = {a for aliases in STATES.values() for a in aliases if len(a) <= 2}


def _alias_pattern(alias: str) -> str:
    return r"(?<![a-z])" + re.escape(alias) + r"(?![a-z])"


def find_states(text: str, *, allow_short: bool = False) -> list[str]:
    """Return canonical states mentioned in `text`, in order of first appearance."""
    lower = text.lower()
    hits: list[tuple[int, str]] = []
    for state, aliases in STATES.items():
        names = [state.lower()] + [a for a in aliases if allow_short or a not in _SHORT_ALIASES]
        positions = [m.start() for n in names for m in re.finditer(_alias_pattern(n), lower)]
        if positions:
            hits.append((min(positions), state))
    hits.sort()
    # "Andhra Pradesh" text also contains "pradesh"; nothing else collides, but drop
    # Delhi when only "new delhi" appears inside a longer state name (not possible) — keep simple.
    return [s for _, s in hits]


def canonical_state(value: str) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    lower = value.lower()
    if lower in {"all india", "all", "india", "pan india", "any"}:
        return "ANY"
    for state, aliases in STATES.items():
        if lower == state.lower() or lower in aliases:
            return state
    found = find_states(value)
    return found[0] if found else None


# ---------------------------------------------------------------- streams ----
STREAMS: dict[str, list[str]] = {
    "engineering": ["b.tech", "btech", "b tech", "b.e.", "engineering", "m.tech", "mtech", "m.e.", "technical degree", "technical diploma", "polytechnic", "computer science", "cse", "ece", "mechanical", "civil engineering"],
    "medical": ["mbbs", "bds", "medical", "medicine", "nursing", "b.sc nursing", "bams", "bhms", "ayush", "physiotherapy", "paramedical"],
    "pharmacy": ["b.pharm", "bpharm", "pharmacy", "m.pharm", "d.pharm"],
    "agriculture": ["agriculture", "agricultural", "b.sc agri", "horticulture", "veterinary", "fisheries", "icar"],
    "law": ["llb", "ll.b", "law", "ba llb", "llm"],
    "management": ["mba", "bba", "management", "pgdm", "bms"],
    "computer-applications": ["bca", "mca", "computer applications"],
    "science": ["b.sc", "bsc", "m.sc", "msc", "science"],
    "commerce": ["b.com", "bcom", "m.com", "mcom", "commerce", "chartered accountan"],
    "arts": ["b.a.", "m.a.", "arts", "humanities", "journalism", "design", "fine arts"],
    "architecture": ["b.arch", "barch", "architecture", "m.arch"],
    "education": ["b.ed", "d.el.ed", "teacher training"],
    "statistics": ["statistics", "isi"],
}

# Streams counted as "technical" by AICTE.
TECHNICAL_STREAMS = ["engineering", "pharmacy", "management", "computer-applications", "architecture"]


def find_streams(text: str) -> list[str]:
    lower = f" {text.lower()} "
    found = []
    for stream, keys in STREAMS.items():
        for key in keys:
            pattern = r"(?<![a-z])" + re.escape(key.strip()) + (r"(?![a-z])" if not key.endswith(" ") else r"\b")
            if re.search(pattern, lower):
                found.append(stream)
                break
    return found
