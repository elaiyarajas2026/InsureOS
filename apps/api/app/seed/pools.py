"""Static pools for synthetic data. All contact data is fictitious (555 exchanges, example.* domains)."""
from __future__ import annotations

# state -> [(city, [zip codes], area code)]
GEO: dict[str, list[tuple[str, list[str], str]]] = {
    "AZ": [("Phoenix", ["85004", "85016", "85032"], "602"), ("Tucson", ["85701", "85719"], "520"), ("Scottsdale", ["85251", "85258"], "480")],
    "CA": [("Los Angeles", ["90012", "90026", "90045"], "213"), ("San Diego", ["92101", "92117"], "619"), ("Sacramento", ["95814", "95822"], "916")],
    "CO": [("Denver", ["80202", "80220", "80237"], "303"), ("Boulder", ["80301", "80304"], "720"), ("Colorado Springs", ["80903", "80920"], "719")],
    "FL": [("Miami", ["33130", "33139", "33156"], "305"), ("Tampa", ["33602", "33611"], "813"), ("Orlando", ["32801", "32819"], "407")],
    "GA": [("Atlanta", ["30303", "30309", "30327"], "404"), ("Savannah", ["31401", "31405"], "912"), ("Marietta", ["30060", "30064"], "770")],
    "IL": [("Chicago", ["60601", "60614", "60657"], "312"), ("Naperville", ["60540", "60564"], "630"), ("Springfield", ["62701", "62704"], "217")],
    "NC": [("Charlotte", ["28202", "28210", "28277"], "704"), ("Raleigh", ["27601", "27615"], "919"), ("Wilmington", ["28401", "28405"], "910")],
    "NY": [("Brooklyn", ["11201", "11215", "11238"], "718"), ("Buffalo", ["14202", "14216"], "716"), ("Albany", ["12203", "12208"], "518")],
    "OH": [("Columbus", ["43215", "43221", "43235"], "614"), ("Cleveland", ["44113", "44120"], "216"), ("Cincinnati", ["45202", "45208"], "513")],
    "PA": [("Philadelphia", ["19103", "19130", "19147"], "215"), ("Pittsburgh", ["15213", "15222"], "412"), ("Harrisburg", ["17101", "17112"], "717")],
    "TX": [("Houston", ["77002", "77019", "77056"], "713"), ("Austin", ["78701", "78704", "78759"], "512"), ("Dallas", ["75201", "75206", "75230"], "214")],
    "WA": [("Seattle", ["98101", "98115", "98122"], "206"), ("Spokane", ["99201", "99223"], "509"), ("Tacoma", ["98402", "98406"], "253")],
}
UNLICENSED_GEO: dict[str, tuple[str, str, str]] = {
    "NV": ("Las Vegas", "89101", "702"), "LA": ("New Orleans", "70112", "504"), "MI": ("Detroit", "48201", "313"),
    "NJ": ("Newark", "07102", "973"), "OR": ("Portland", "97201", "503"),
}
COASTAL_CITIES = {"Miami", "Tampa", "Savannah", "Wilmington", "Houston", "San Diego"}
WILDFIRE_CITIES = {"Boulder": 55, "Colorado Springs": 48, "Los Angeles": 62, "San Diego": 52, "Spokane": 45, "Scottsdale": 38, "Tucson": 35}

STREETS = [
    "Maple", "Oak", "Cedar", "Pine", "Elm", "Willow", "Lakeview", "Hillcrest", "Sunset", "Ridge", "Meadow", "Park",
    "Washington", "Lincoln", "Jefferson", "Highland", "Riverside", "Magnolia", "Chestnut", "Birch", "Aspen", "Juniper",
    "Harbor", "Forest", "Spring", "Valley", "Summit", "Prairie", "Canyon", "Bayshore",
]
STREET_TYPES = ["St", "Ave", "Dr", "Ln", "Rd", "Ct", "Blvd", "Way", "Pl"]

FIRST_NAMES = [
    "James", "Maria", "Robert", "Aisha", "Michael", "Priya", "David", "Mei", "William", "Fatima", "Daniel", "Sofia",
    "Joseph", "Olivia", "Carlos", "Emma", "Thomas", "Ava", "Andre", "Isabella", "Kevin", "Mia", "Brian", "Chloe",
    "Luis", "Grace", "Ethan", "Hannah", "Marcus", "Zoe", "Ryan", "Leah", "Nathan", "Yuki", "Samuel", "Amara",
    "Jordan", "Elena", "Tyler", "Nadia", "Omar", "Rachel", "Diego", "Lauren", "Hiro", "Taylor", "Kwame", "Megan",
    "Raj", "Camila", "Victor", "Sarah", "Jamal", "Lily", "Patrick", "Ana", "Derek", "Jasmine", "Ivan", "Rosa",
    "Malik", "Natalie", "Wei", "Brooke", "Eli", "Gabriela", "Owen", "Keisha", "Dmitri", "Alicia",
]
LAST_NAMES = [
    "Smith", "Johnson", "Garcia", "Patel", "Nguyen", "Williams", "Brown", "Martinez", "Chen", "Davis", "Rodriguez",
    "Kim", "Wilson", "Anderson", "Thomas", "Hernandez", "Moore", "Okafor", "Jackson", "Lee", "Thompson", "White",
    "Lopez", "Harris", "Clark", "Lewis", "Robinson", "Walker", "Young", "Allen", "King", "Wright", "Scott", "Torres",
    "Hill", "Flores", "Green", "Adams", "Nelson", "Baker", "Rivera", "Campbell", "Mitchell", "Carter", "Roberts",
    "Shah", "Ivanova", "Mensah", "Tanaka", "Sullivan", "Murphy", "Bennett", "Reyes", "Cruz", "Morales", "Ortiz",
    "Gupta", "Haddad", "Novak", "Fischer", "Kowalski", "Brooks", "Price", "Hughes", "Diaz", "Ramos",
]
OCCUPATIONS = [
    "Software Engineer", "Registered Nurse", "Teacher", "Accountant", "Sales Manager", "Electrician", "Physician",
    "Marketing Specialist", "Attorney", "Retail Associate", "Project Manager", "Mechanic", "Pharmacist", "Graphic Designer",
    "Police Officer", "Chef", "Real Estate Agent", "Data Analyst", "Civil Engineer", "Dental Hygienist", "Truck Driver",
    "Small Business Owner", "Consultant", "Retired", "Student", "Firefighter", "Architect", "Social Worker",
]

# make, model, body_type, base new value
VEHICLES = [
    ("Toyota", "Camry", "SEDAN", 29000), ("Honda", "Civic", "SEDAN", 25000), ("Honda", "CR-V", "SUV", 32000),
    ("Toyota", "RAV4", "SUV", 33000), ("Ford", "F-150", "TRUCK", 45000), ("Chevrolet", "Silverado", "TRUCK", 44000),
    ("Tesla", "Model 3", "EV", 42000), ("Tesla", "Model Y", "EV", 47000), ("Subaru", "Outback", "SUV", 31000),
    ("Hyundai", "Elantra", "SEDAN", 22000), ("Kia", "Telluride", "SUV", 40000), ("Nissan", "Altima", "SEDAN", 27000),
    ("Jeep", "Grand Cherokee", "SUV", 43000), ("Honda", "Odyssey", "MINIVAN", 39000), ("BMW", "X5", "SUV", 66000),
    ("Mercedes-Benz", "C300", "SEDAN", 48000), ("Ford", "Mustang", "SPORTS", 38000), ("Toyota", "Tacoma", "TRUCK", 36000),
    ("Mazda", "CX-5", "SUV", 30000), ("Volkswagen", "Jetta", "SEDAN", 23000), ("Porsche", "911", "SPORTS", 125000),
    ("Rivian", "R1S", "EV", 85000), ("Lexus", "RX 350", "SUV", 52000), ("Chevrolet", "Equinox", "SUV", 29000),
]
COMMERCIAL_VEHICLES = [
    ("Ford", "Transit 250", "LIGHT", 48000), ("Ram", "ProMaster 2500", "LIGHT", 45000), ("Ford", "F-350", "MEDIUM", 58000),
    ("Isuzu", "NPR-HD", "MEDIUM", 72000), ("Freightliner", "M2 106", "HEAVY", 115000), ("Chevrolet", "Express 3500", "LIGHT", 42000),
]
LIENHOLDERS = ["Lakeside Credit Union", "First Harbor Auto Finance", "Summit Bank Auto Loans", "Greenway Financial"]
MORTGAGEES = ["Keystone Home Lending ISAOA", "Bluebird Mortgage Co. ISAOA", "Cornerstone Savings Bank ISAOA", "Union Ridge Mortgage ISAOA"]

# Fictitious competitor carriers
CARRIERS = {"Granite Shield Insurance": 0.97, "Pioneer Mutual": 1.04, "Bluewater Casualty": 0.92, "Summit General": 1.09}
PRIOR_CARRIERS = list(CARRIERS) + ["Evergreen Auto Club", "Coastline Direct"]

# business_class -> (name stems, NAICS)
BUSINESS_CLASSES: dict[str, tuple[list[str], str]] = {
    "OFFICE": (["Brightline Consulting", "Northstar Advisory", "Keystone Analytics"], "541611"),
    "PROFESSIONAL_SERVICES": (["Harbor Legal Group", "Clearview Accounting", "Atlas Engineering"], "541330"),
    "MEDICAL_OFFICE": (["Riverbend Family Dental", "Oakwood Pediatrics", "Summit Physical Therapy"], "621210"),
    "RETAIL": (["Copper Kettle Home Goods", "Urban Thread Boutique", "Trailhead Outfitters"], "448140"),
    "WHOLESALE": (["Gulf Coast Supply Co", "Prairie Wholesale Foods", "Metro Electrical Distributors"], "423610"),
    "ARTISAN_CONTRACTOR": (["Precision HVAC Services", "Bluebird Painting", "Ironwood Carpentry"], "238220"),
    "RESTAURANT": (["Saffron Table Bistro", "Smokehouse 54 BBQ", "Little Lisbon Cafe"], "722511"),
    "AUTO_REPAIR": (["Midtown Auto Care", "Gearhead Garage", "Eastside Transmission"], "811111"),
    "MANUFACTURING_LIGHT": (["Cascade Cabinetry", "Lumen Printworks", "Sterling Metal Fabrication"], "332322"),
    "CANNABIS": (["Green Harvest Dispensary"], "453998"),
    "NIGHTCLUB": (["Neon Pulse Nightclub"], "722410"),
}

CAMPAIGNS = ["SPRING_BUNDLE_26", "NEW_MOVER_Q3", "EV_OWNERS_26", "SMALL_BIZ_CYBER", "LIFE_AWARENESS_SEPT", "REFER_A_FRIEND"]
BROKERS = [("Meridian Insurance Brokers", "submissions@meridian-brokers.example.com"),
           ("Coastal Risk Partners", "uw@coastalrisk.example.com"),
           ("Heartland Agency Group", "newbiz@heartland-agency.example.com")]

LOSS_NARRATIVES = {
    "COLLISION": [
        "Rear-ended at a red light on {street}; other driver admitted fault at scene.",
        "Backed into a pole in a parking garage, damage to rear bumper and tailgate.",
        "Side-swiped while merging on the interstate near {city}; minor damage to driver side doors.",
        "Lost traction on wet road and struck a guardrail; front end damage, airbags did not deploy.",
    ],
    "COMPREHENSIVE": ["Tree limb fell on vehicle during storm, dented roof and cracked sunroof.",
                      "Struck a deer on a rural road at night, damage to grille and hood."],
    "GLASS": ["Rock chip from a gravel truck spread into a crack across the windshield.",
              "Windshield cracked by road debris on the highway."],
    "THEFT": ["Vehicle stolen overnight from apartment parking lot; police report filed.",
              "Catalytic converter stolen while parked at work."],
    "VANDALISM": ["Vehicle keyed along both sides and tires slashed in driveway."],
    "LIABILITY_BI": ["Insured failed to yield making a left turn; other driver reports neck and back pain.",
                     "Low-speed collision in intersection; claimant transported to clinic complaining of soft tissue injuries."],
    "WATER_DAMAGE": ["Supply line to the upstairs washing machine burst, water damage to ceiling and hardwood floors below.",
                     "Water heater failed and leaked into the finished basement."],
    "FIRE": ["Kitchen grease fire spread to cabinets and range hood before being extinguished.",
             "Electrical fire in garage originating from a space heater."],
    "WIND_HAIL": ["Hailstorm damaged roof shingles, gutters and window screens.",
                  "High winds tore off sections of roof and damaged the fence."],
    "BURGLARY": ["Home broken into while family was away; laptop, jewelry and TV stolen."],
    "LIGHTNING": ["Lightning strike caused power surge damaging HVAC system and electronics."],
    "SLIP_AND_FALL": ["Customer slipped on wet floor near the entrance and injured wrist."],
    "CYBER_INCIDENT": ["Ransomware encrypted the office file server; attackers demanded payment in bitcoin."],
    "MYSTERIOUS_DISAPPEARANCE": ["Scheduled diamond ring missing after a trip; cannot locate."],
}

# Disjoint from FIRST_NAMES/LAST_NAMES so background watchlist entries never collide with seeded customers.
WATCHLIST_PERSONS = [
    "Viktor Strand", "Lyle Hargrove", "Celeste Arbogast", "Dwayne Pruitt", "Imelda Voss", "Garrett Quinlan",
    "Shonda Whitlock", "Bram Ellery", "Tamsin Rourke", "Ezekiel Marrow", "Odessa Fairbanks", "Rocco Lindqvist",
]
