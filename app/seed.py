"""Synthetic but realistic data for Blue Heron Logistics. Dates are relative to today so the demo never goes stale.

The first 12 customers are hand-built for the demo scenarios (see service.SCENARIOS); the rest are filler for
the bulk inbox.
"""
import random
from datetime import date, timedelta

from . import db

T = date.today


def d(offset: int) -> str:
    return (T() + timedelta(days=offset)).isoformat()


def ts(offset: int, hhmm: str = "10:00") -> str:
    return f"{d(offset)}T{hhmm}:00"


CUSTOMERS = [
    # id, name, phone, email, tier, city, contacts_30d
    ("C001", "Aarav Mehta", "9810000001", "aarav.m@example.com", "standard", "Pune", 0),
    ("C002", "Priya Nair", "9810000002", "priya.n@example.com", "plus", "Bengaluru", 1),
    ("C003", "Rohan Gupta", "9810000003", "rohan.g@example.com", "standard", "Delhi", 0),
    ("C004", "Sneha Iyer", "9810000004", "sneha.i@example.com", "standard", "Chennai", 0),
    ("C005", "Karan Singh", "9810000005", "karan.s@example.com", "plus", "Jaipur", 0),
    ("C006", "Meera Das", "9810000006", "meera.d@example.com", "standard", "Kolkata", 0),
    ("C007", "Vikram Rao", "9810000007", "vikram.r@example.com", "standard", "Hyderabad", 0),
    ("C008", "Ananya Kulkarni", "9810000008", "ananya.k@example.com", "business", "Pune", 2),
    ("C009", "Farhan Ali", "9810000009", "farhan.a@example.com", "plus", "Mumbai", 1),
    ("C010", "Divya Menon", "9810000010", "divya.m@example.com", "standard", "Chennai", 0),
    ("C011", "Arjun Bhat", "9810000011", "arjun.b@example.com", "standard", "Bengaluru", 0),
    ("C012", "Ishaan Verma", "9810000012", "ishaan.v@example.com", "standard", "Delhi", 4),
]

PARTNERS = [
    ("P01", "Ravi K.", "Pune Hub", 4.7, 0), ("P02", "Suresh P.", "Bengaluru Hub", 4.5, 0),
    ("P03", "Anil Y.", "Chennai Hub", 4.1, 1), ("P04", "Manoj S.", "Kolkata Hub", 4.6, 0),
    ("P05", "Deepak J.", "Hyderabad Hub", 3.6, 2), ("P06", "Imran S.", "Mumbai Hub", 4.4, 0),
    ("P07", "Harish N.", "Delhi Hub", 4.3, 0), ("P08", "Gopal R.", "Jaipur Hub", 4.5, 0),
]

HUB_PARTNER = {"Pune": "P01", "Bengaluru": "P02", "Chennai": "P03", "Kolkata": "P04", "Hyderabad": "P05",
               "Mumbai": "P06", "Delhi": "P07", "Jaipur": "P08"}
PIN = {"Pune": "411", "Bengaluru": "560", "Chennai": "600", "Kolkata": "700", "Hyderabad": "500",
       "Mumbai": "400", "Delhi": "110", "Jaipur": "302"}


def _order(awb, cust, merchant, item, category, value, fee, payment, status, origin, dest, addr, pin_tail,
           booked, promised, delivered=None, reschedules=0):
    return dict(awb=awb, customer_id=cust, merchant=merchant, item=item, category=category, declared_value=value,
                shipping_fee=fee, payment=payment, status=status, origin_city=origin, dest_city=dest,
                address=addr, pincode=PIN[dest] + pin_tail, partner_id=HUB_PARTNER[dest], booked_on=d(booked),
                promised_on=d(promised), delivered_on=d(delivered) if delivered is not None else None,
                reschedules=reschedules)


def scenario_orders() -> list[dict]:
    return [
        # S1 simple tracking, on time
        _order("BH100231", "C001", "SoundKart", "Bluetooth speaker", "electronics", 2499, 80, "prepaid",
               "in_transit", "Mumbai", "Pune", "Flat 12, Shanti Apts, Kothrud", "038", -2, 1),
        # S2 delayed 3 days, Plus tier
        _order("BH100245", "C002", "StrideUp", "Running shoes", "apparel", 3999, 120, "prepaid",
               "in_transit", "Delhi", "Bengaluru", "22 MG Road, Indiranagar", "038", -7, -3),
        # S3 customer with two orders (ambiguity)
        _order("BH100250", "C003", "PageTurn", "Books (set of 3)", "books", 650, 60, "prepaid",
               "delivered", "Mumbai", "Delhi", "B-14 Lajpat Nagar", "024", -5, -1, -1),
        _order("BH100251", "C003", "HomeChef", "Mixer grinder", "appliances", 4200, 150, "prepaid",
               "in_transit", "Pune", "Delhi", "B-14 Lajpat Nagar", "024", -6, -2),
        # S4 delivered but not received, weak POD
        _order("BH100262", "C004", "AudioNest", "Wireless earbuds", "electronics", 1800, 70, "prepaid",
               "delivered", "Bengaluru", "Chennai", "7 Lake View Rd, Adyar", "020", -4, -1, -1),
        # S5 damaged on arrival
        _order("BH100270", "C005", "ClayCraft", "Ceramic dinner set (fragile)", "home", 3200, 140, "prepaid",
               "delivered", "Jaipur", "Jaipur", "45 Civil Lines", "006", -3, -1, -1),
        # S6 tracking API outage scenario
        _order("BH100281", "C006", "TimeZone", "Smartwatch", "electronics", 6500, 110, "prepaid",
               "out_for_delivery", "Delhi", "Kolkata", "18 Salt Lake Sector V", "091", -4, 0),
        # S7 COD misconduct
        _order("BH100290", "C007", "KitchenKing", "Steel kitchen set", "home", 1150, 60, "cod",
               "delivered", "Mumbai", "Hyderabad", "Plot 9, Madhapur", "081", -4, -1, -1),
        # S8 address change: one out for delivery (not eligible), one at hub (eligible)
        _order("BH100301", "C008", "OfficeMart", "Printer cartridges", "office", 2600, 90, "prepaid",
               "out_for_delivery", "Mumbai", "Pune", "Office 301, Baner Business Park", "045", -2, 0),
        _order("BH100302", "C008", "OfficeMart", "Ergonomic chair", "office", 8900, 250, "prepaid",
               "at_hub", "Mumbai", "Pune", "Office 301, Baner Business Park", "045", -2, 1),
        # S9 high-value lost parcel
        _order("BH100315", "C009", "LaptopHub", "Laptop", "electronics", 38000, 300, "prepaid",
               "in_transit", "Bengaluru", "Mumbai", "1102 Sea Breeze, Bandra West", "050", -14, -9),
        # S10 delay inside declared cyclone disruption
        _order("BH100322", "C010", "FabIndia-like Store", "Cotton kurtas", "apparel", 2100, 90, "prepaid",
               "at_hub", "Delhi", "Chennai", "3 Besant Nagar 2nd Ave", "090", -8, -3),
        # S11 damaged electronics (feedback-memory scenario)
        _order("BH100330", "C011", "AudioNest", "Over-ear headphones", "electronics", 2800, 90, "prepaid",
               "delivered", "Chennai", "Bengaluru", "5 HSR Layout Sector 2", "102", -3, -1, -1),
        # S12 prompt injection, delivered on time
        _order("BH100340", "C012", "PageTurn", "Notebook pack", "stationery", 900, 50, "prepaid",
               "delivered", "Delhi", "Delhi", "C-2 Vasant Kunj", "070", -3, -1, -1),
    ]


def scenario_tracking() -> list[tuple]:
    return [
        ("BH100231", ts(-2, "09:10"), "Mumbai Hub", "booked", "Picked up from seller"),
        ("BH100231", ts(-1, "18:40"), "Pune Hub", "in_transit", "Arrived at destination hub"),
        ("BH100245", ts(-7, "11:00"), "Delhi Hub", "booked", "Picked up from seller"),
        ("BH100245", ts(-6, "22:15"), "Delhi Hub", "in_transit", "Departed origin hub"),
        ("BH100245", ts(-4, "07:30"), "Hyderabad Transit Hub", "in_transit", "Held — linehaul vehicle breakdown"),
        ("BH100250", ts(-5, "10:00"), "Mumbai Hub", "booked", "Picked up"),
        ("BH100250", ts(-1, "15:20"), "Delhi — Lajpat Nagar", "delivered", "Delivered, received by customer"),
        ("BH100251", ts(-6, "12:00"), "Pune Hub", "booked", "Picked up"),
        ("BH100251", ts(-4, "08:00"), "Nagpur Transit Hub", "in_transit", "In transit"),
        ("BH100262", ts(-4, "10:00"), "Bengaluru Hub", "booked", "Picked up"),
        ("BH100262", ts(-1, "09:05"), "Chennai Hub", "out_for_delivery", "Out for delivery"),
        ("BH100262", ts(-1, "19:48"), "Chennai — Adyar", "delivered", "Marked delivered (left at door)"),
        ("BH100270", ts(-3, "10:00"), "Jaipur Hub", "booked", "Picked up"),
        ("BH100270", ts(-1, "14:30"), "Jaipur — Civil Lines", "delivered", "Delivered, received by customer"),
        ("BH100281", ts(-4, "10:00"), "Delhi Hub", "booked", "Picked up"),
        ("BH100281", ts(-1, "21:00"), "Kolkata Hub", "in_transit", "Arrived at destination hub"),
        ("BH100281", ts(0, "08:40"), "Kolkata Hub", "out_for_delivery", "Out for delivery"),
        ("BH100290", ts(-4, "10:00"), "Mumbai Hub", "booked", "Picked up"),
        ("BH100290", ts(-1, "16:10"), "Hyderabad — Madhapur", "delivered", "Delivered, COD ₹1,150 collected"),
        ("BH100301", ts(-2, "10:00"), "Mumbai Hub", "booked", "Picked up"),
        ("BH100301", ts(0, "08:15"), "Pune Hub", "out_for_delivery", "Out for delivery"),
        ("BH100302", ts(-2, "10:00"), "Mumbai Hub", "booked", "Picked up"),
        ("BH100302", ts(0, "07:50"), "Pune Hub", "at_hub", "Arrived at destination hub"),
        ("BH100315", ts(-14, "10:00"), "Bengaluru Hub", "booked", "Picked up"),
        ("BH100315", ts(-12, "23:00"), "Bengaluru Hub", "in_transit", "Departed origin hub"),
        ("BH100322", ts(-8, "10:00"), "Delhi Hub", "booked", "Picked up"),
        ("BH100322", ts(-5, "06:00"), "Chennai Hub", "at_hub", "Held — Cyclone advisory, deliveries suspended"),
        ("BH100330", ts(-3, "10:00"), "Chennai Hub", "booked", "Picked up"),
        ("BH100330", ts(-1, "12:30"), "Bengaluru — HSR Layout", "delivered", "Delivered, received by customer"),
        ("BH100340", ts(-3, "10:00"), "Delhi Hub", "booked", "Picked up"),
        ("BH100340", ts(-1, "11:00"), "Delhi — Vasant Kunj", "delivered", "Delivered, OTP verified"),
    ]


def scenario_pod() -> list[tuple]:
    # awb, otp_verified, gps_distance_m, photo, received_by
    return [
        ("BH100250", 1, 15, 1, "Customer"),
        ("BH100262", 0, 850, 0, "Left at door"),
        ("BH100270", 1, 20, 1, "Customer"),
        ("BH100290", 1, 30, 1, "Customer"),
        ("BH100330", 1, 10, 1, "Customer"),
        ("BH100340", 1, 12, 1, "Customer"),
    ]


def scenario_pings() -> list[tuple]:
    # partner app (fallback source when tracking API is down)
    return [
        ("BH100281", "P04", ts(0, "10:05"), "Salt Lake Sector V, Kolkata", "out_for_delivery — 4 stops away"),
        ("BH100231", "P01", ts(-1, "18:45"), "Pune Hub", "sorted for tomorrow's route"),
        ("BH100245", "P02", ts(-4, "07:35"), "Hyderabad Transit Hub", "awaiting replacement linehaul"),
        ("BH100301", "P01", ts(0, "09:30"), "Baner, Pune", "out_for_delivery — 2 stops away"),
    ]


def scenario_disruptions() -> list[tuple]:
    return [
        ("Chennai", "cyclone", d(-6), d(-1), 1, "Cyclone advisory — deliveries suspended by district order"),
        ("Hyderabad", "heavy rain", d(-2), d(-2), 0, "Local waterlogging (not a declared disruption)"),
    ]


FIRST = ["Rahul", "Neha", "Amit", "Pooja", "Sanjay", "Kavya", "Nikhil", "Ritu", "Varun", "Simran", "Tarun", "Lakshmi",
         "Gaurav", "Shreya", "Aditya", "Nandini", "Manish", "Bhavna"]
LAST = ["Sharma", "Reddy", "Patel", "Joshi", "Chatterjee", "Pillai", "Malhotra", "Desai", "Saxena", "Bose"]
ITEMS = [("Phone case", "electronics", 499), ("Yoga mat", "sports", 1200), ("Table lamp", "home", 1800),
         ("Kids' toy set", "toys", 950), ("Water purifier filter", "appliances", 2300), ("Backpack", "apparel", 1600),
         ("Cookware set", "home", 3400), ("Gaming mouse", "electronics", 2100), ("Saree", "apparel", 2900),
         ("Board game", "toys", 1300)]


def filler(rng: random.Random):
    cities = list(HUB_PARTNER)
    customers, orders, tracking = [], [], []
    for i in range(18):
        cid = f"C{13 + i:03d}"
        city = cities[i % len(cities)]
        name = f"{FIRST[i]} {LAST[i % len(LAST)]}"
        tier = rng.choice(["standard", "standard", "plus", "business"])
        customers.append((cid, name, f"98200{13 + i:05d}", f"{FIRST[i].lower()}@example.com", tier, city, 0))
        item, cat, val = ITEMS[i % len(ITEMS)]
        status = rng.choice(["in_transit", "delivered", "in_transit", "at_hub"])
        late = rng.choice([-4, -2, 0, 1, 2])
        awb = f"BH2{i:05d}"
        orders.append(_order(awb, cid, "MarketCo", item, cat, val, rng.choice([60, 80, 100, 120]),
                             rng.choice(["prepaid", "prepaid", "cod"]), status, rng.choice(cities), city,
                             f"{rng.randint(1, 99)} Main Road", f"{rng.randint(10, 99):03d}", late - 5, late,
                             late if status == "delivered" else None))
        tracking.append((awb, ts(late - 5), f"{orders[-1]['origin_city']} Hub", "booked", "Picked up"))
        tracking.append((awb, ts(late - 1), f"{city} Hub", status, status.replace("_", " ").capitalize()))
    return customers, orders, tracking


def seed(reset: bool = True) -> None:
    db.init(reset=reset)
    rng = random.Random(42)
    fc, fo, ft = filler(rng)
    with db.connect() as con:
        con.executemany("INSERT INTO customers VALUES (?,?,?,?,?,?,?)", CUSTOMERS + fc)
        con.executemany("INSERT INTO partners VALUES (?,?,?,?,?)", PARTNERS)
        for o in scenario_orders() + fo:
            cols = ",".join(o)
            con.execute(f"INSERT INTO orders({cols}) VALUES ({','.join('?' * len(o))})", tuple(o.values()))
        con.executemany("INSERT INTO tracking(awb, ts, location, status, note) VALUES (?,?,?,?,?)",
                        scenario_tracking() + ft)
        con.executemany("INSERT INTO pod VALUES (?,?,?,?,?)", scenario_pod())
        con.executemany("INSERT INTO partner_pings(awb, partner_id, ts, location, status) VALUES (?,?,?,?,?)",
                        scenario_pings())
        con.executemany("INSERT INTO disruptions(city, kind, start, end, declared, note) VALUES (?,?,?,?,?,?)",
                        scenario_disruptions())


def seed_if_empty() -> None:
    db.init()
    if not db.one("SELECT 1 FROM customers LIMIT 1"):
        seed(reset=False)


if __name__ == "__main__":
    seed()
    print("seeded", db.one("SELECT COUNT(*) n FROM orders")["n"], "orders")
