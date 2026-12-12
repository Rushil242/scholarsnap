"""Official state scholarship portals (each URL answered HTTP 200 on 12 Dec 2026).

ScholarSnap scrapes scheme-level data for central schemes (NSP, AICTE), Karnataka (SSP)
and private scholarships. For other states we point to the state's own official portal
instead of guessing its schemes. States whose portal did not respond are left out.
"""

STATE_PORTALS: dict[str, list[tuple[str, str]]] = {
    "Maharashtra": [("MahaDBT", "https://mahadbt.maharashtra.gov.in")],
    "Uttar Pradesh": [("UP Scholarship", "https://scholarship.up.gov.in")],
    "Telangana": [("Telangana ePASS", "https://telanganaepass.cgg.gov.in")],
    "Andhra Pradesh": [("Jnanabhumi", "https://jnanabhumi.ap.gov.in")],
    "West Bengal": [("OASIS (SC/ST/OBC)", "https://oasis.gov.in")],
    "Rajasthan": [("SJE Rajasthan", "https://sje.rajasthan.gov.in")],
    "Gujarat": [("Digital Gujarat", "https://www.digitalgujarat.gov.in")],
    "Kerala": [("DCE Scholarships", "https://dcescholarship.kerala.gov.in"),
               ("e-Grantz (SC/ST/OBC)", "https://egrantz.kerala.gov.in")],
    "Haryana": [("Har Chhatravratti", "https://harchhatravratti.highereduhry.ac.in")],
    "Odisha": [("State Scholarship Portal", "https://scholarship.odisha.gov.in")],
    "Punjab": [("Punjab Scholarships", "https://scholarships.punjab.gov.in")],
    "Jharkhand": [("e-Kalyan", "https://ekalyan.cgg.gov.in")],
    "Himachal Pradesh": [("HP ePASS", "https://hpepass.cgg.gov.in")],
    "Chhattisgarh": [("Post-Matric Scholarship", "https://postmatric-scholarship.cg.nic.in")],
}

# States whose schemes ScholarSnap already lists one by one.
COVERED_STATES = {"Karnataka"}


def portal_line(state: str | None) -> str:
    if not state or state in COVERED_STATES:
        return ""
    portals = STATE_PORTALS.get(state)
    if not portals:
        return (f"🏛️ I list central and private scholarships for {state}. For {state} government schemes, "
                "check your state's scholarship portal or the National Scholarship Portal (scholarships.gov.in).")
    links = " · ".join(f"[{name}]({url})" for name, url in portals)
    return f"🏛️ {state} government scholarships: apply on the official state portal: {links}"
