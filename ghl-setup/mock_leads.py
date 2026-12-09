"""20 clearly fake leads for the TEST sub-account. Emails @example.com, phones in the fictional +1 202-555-0100..0119 range."""
_raw = [
    ("Ava", "Mitchell", "Online coaching", 85000, 15000, "Leads stall after the first call", "This month", "Yes", "Ran ads before"),
    ("Ben", "Carter", "Agency", 42000, 8000, "Closers miss follow-ups", "Next 30 days", "Yes", "Hired closers before"),
    ("Chloe", "Ramos", "E-commerce", 12000, 2000, "Not sure yet", "Just looking", "No - partner decides", "None"),
    ("Daniel", "Okafor", "Consulting", 130000, 25000, "Need to scale sales team", "Immediately", "Yes", "Scaled to 7 figures before"),
    ("Emma", "Novak", "Fitness coaching", 9000, 1000, "Want more clients", "In 3 months", "Yes", "None"),
    ("Felix", "Huang", "SaaS", 60000, 10000, "Low show rate on demos", "This month", "Yes", "Used setters"),
    ("Grace", "Adeyemi", "Real estate coaching", 35000, 6000, "Inconsistent closing", "Next 30 days", "Yes", "Some"),
    ("Hugo", "Laurent", "Course creator", 5000, 0, "", "", "", ""),
    ("Isla", "Brennan", "Agency", 75000, 12000, "Want an AI setter", "Immediately", "Yes", "Tried a dialer"),
    ("Jack", "Moreau", "Local services", 20000, 3000, "Need more booked calls", "In 2 months", "No - co-founder", "None"),
    ("Kira", "Sato", "High-ticket coaching", 150000, 30000, "Closer performance varies a lot", "This month", "Yes", "Runs a sales team"),
    ("Liam", "Petrov", "Info products", 28000, 5000, "Follow-up is manual", "Next 30 days", "Yes", "Some"),
    ("Maya", "Fischer", "Consulting", 50000, 9000, "Revenue tracking is a mess", "This month", "Yes", "Uses spreadsheets"),
    ("Noah", "Diallo", "Agency", 15000, 1500, "Cheap leads", "Later", "Yes", "None"),
    ("Olivia", "Grant", "Coaching", 95000, 18000, "Want 100% accurate cash per call", "Immediately", "Yes", "Has a tracker"),
    ("Pablo", "Vega", "E-commerce", 40000, 7000, "Abandoned applications", "Next 30 days", "Yes", "Some"),
    ("Quinn", "Harper", "Fitness", 7000, 500, "Not sure", "Just looking", "No", "None"),
    ("Rosa", "Ibrahim", "Course creator", 65000, 11000, "Closers don't follow the script", "This month", "Yes", "Has 3 closers"),
    ("Sam", "Whitfield", "Agency", 110000, 20000, "Need more qualified calls", "Immediately", "Yes", "Runs outbound"),
    ("Tara", "Lindqvist", "Coaching", 22000, 4000, "Show rate is low", "Next 30 days", "Yes", "Some"),
]
LEADS = []
for i, (f, l, bt, rev, bud, prob, urg, dm, exp) in enumerate(_raw):
    LEADS.append({"first": f, "last": l, "email": f"{f.lower()}.{l.lower()}@example.com", "phone": f"+1202555{100 + i:04d}",
                  "fields": {"app_business_type": bt, "app_monthly_revenue": rev, "app_budget": bud, "app_problem": prob,
                             "app_urgency": urg, "app_decision_maker": dm, "app_previous_experience": exp}})
