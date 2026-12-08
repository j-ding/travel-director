from app.intelligence.places import CITY_ALIASES, METROS, airports, airports_for, country_code, place_code, resolve


def test_curated_codes_exist_in_dataset():
    missing = [a for aps in METROS.values() for a in aps if a not in airports()]
    missing += [c for c in CITY_ALIASES.values() if c not in METROS and c not in airports()]
    assert missing == []


def test_resolution_of_real_feed_cities():
    cases = {("San Francisco", "US"): "SFO", ("New York", "US"): "NYC", ("Washington D.C.", "US"): "WAS",
             ("Phoenix", "US"): "PHX", ("San Jose", "US"): "SJC", ("Cork", "Ireland"): "ORK",
             ("St. Maarten", None): "SXM", ("Ho Chi Minh City", "Vietnam"): "SGN", ("Manila", "Philippines"): "MNL",
             ("Dubai", "United Arab Emirates"): "DXB", ("Taipei", "Taiwan"): "TPE", ("Liberia", "Costa Rica"): "LIR",
             ("Nassau", "Bahamas"): "NAS", ("Tokyo", "Japan"): "TYO", ("Santiago", "Chile"): "SCL"}
    for (city, country), code in cases.items():
        assert resolve(city, country).code == code, city


def test_ambiguity_is_not_guessed():
    r = resolve("Portland", "US")
    assert r.code is None and r.method == "ambiguous" and set(r.candidates) == {"PDX", "PWM"}
    assert resolve("Santiago").code is None
    assert resolve("Narnia").method == "unresolved"
    # A curated alias in the wrong country falls through to the data (London, Ontario).
    assert resolve("London", "Canada").code == "YXU"


def test_codes_and_metros():
    assert place_code("JFK") == "NYC" and place_code("ATL") == "ATL" and place_code("nrt") == "TYO"
    assert airports_for("NYC") == ["JFK", "EWR", "LGA"] and airports_for("ATL") == ["ATL"]
    assert resolve("JFK").code == "NYC"
    assert country_code("United Arab Emirates") == "AE" and country_code("UK") == "GB"
