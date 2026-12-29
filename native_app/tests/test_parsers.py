from g2y_native.parsers import (
    extract_csrf_token,
    parse_konferans_showcase,
    parse_mennen_trips,
    strip_tags,
)


def test_extract_csrf_prefers_meta_tag():
    html = (
        '<html><head><meta name="csrf-token" content="tok-meta"></head>'
        '<body><input type="hidden" name="csrf_token" value="tok-input"></body></html>'
    )
    assert extract_csrf_token(html) == "tok-meta"


def test_extract_csrf_supports_single_quotes_and_attribute_order():
    html = "<meta content='tok-1' name='csrf-token' />"
    assert extract_csrf_token(html) == "tok-1"


def test_extract_csrf_falls_back_to_hidden_input():
    html = '<form><input type="hidden" name="csrf_token" value="tok-form"></form>'
    assert extract_csrf_token(html) == "tok-form"
    assert extract_csrf_token("<html><body>no token</body></html>") == ""
    assert extract_csrf_token(None) == ""


def test_parse_mennen_trips_extracts_cards_and_dedupes():
    html = """
    <div class="mn-trip-list">
      <a class="mn-trip-card" href="/mennenm/trip/12">
        <div class="mn-trip-route">
          <i class="fas fa-map-marker-alt"></i> Pòtoprens
          <i class="fas fa-long-arrow-alt-right"></i>
          <i class="fas fa-flag-checkered"></i> Okay
        </div>
        <div class="mn-trip-meta">Jodi a 08:00 • 3 plas</div>
        <div class="mn-trip-price">2,500 <small>Gk</small></div>
        <span class="mn-chip negotiating" style="margin-top:6px">Negosyasyon</span>
      </a>
      <a href="https://www.glory2yah.net/mennenm/trip/13">
        <div class="x mn-trip-route">Okay &rarr; Jeremi</div>
        <span class="mn-chip cancelled">Anile</span>
      </a>
      <a href="/mennenm/trip/12"><div class="mn-trip-route">Duplicate</div></a>
      <a href="/mennenm/other/99">Not a trip</a>
    </div>
    """
    trips = parse_mennen_trips(html)
    assert [t["trip_id"] for t in trips] == [12, 13]
    assert trips[0]["route"] == "Pòtoprens Okay"
    assert "3 plas" in trips[0]["meta"]
    assert trips[0]["price"] == "2,500 Gk"
    assert trips[0]["status"] == "negotiating"
    assert trips[1]["route"] == "Okay → Jeremi"
    assert trips[1]["meta"] == ""
    assert trips[1]["price"] == ""
    assert trips[1]["status"] == "cancelled"


def test_parse_mennen_trips_degrades_gracefully():
    assert parse_mennen_trips("") == []
    assert parse_mennen_trips("<p>Pa gen vwayaj</p>") == []
    assert parse_mennen_trips(None) == []

    minimal = '<a href="/mennenm/trip/7">no inner divs</a>'
    trips = parse_mennen_trips(minimal)
    assert trips == [{
        "trip_id": 7,
        "route": "Vwayaj #7",
        "meta": "",
        "price": "",
        "status": "",
    }]


def test_parse_konferans_showcase_extracts_data_attributes():
    html = """
    <div class="konf-scroll-item" data-type="Video" data-title="Konf Espwa"
         data-description="Mesaj &amp; temwayaj" data-room="KONF1"
         data-url="/media/abc.mp4" data-created="2026-01-02" data-size="12 Mo"></div>
    <div class="konf-scroll-item" data-title="Audio sèl" data-url="/media/a.mp3"></div>
    <div class="konf-scroll-item"></div>
    <div class="other-item" data-title="Ignored"></div>
    """
    items = parse_konferans_showcase(html)
    assert len(items) == 2
    first = items[0]
    assert first["type"] == "video"
    assert first["title"] == "Konf Espwa"
    assert first["description"] == "Mesaj & temwayaj"
    assert first["room"] == "KONF1"
    assert first["url"] == "/media/abc.mp4"
    assert first["created"] == "2026-01-02"
    assert first["size"] == "12 Mo"
    assert items[1]["title"] == "Audio sèl"
    assert items[1]["type"] == ""
    assert parse_konferans_showcase("") == []
    assert parse_konferans_showcase(None) == []


def test_konferans_title_default_when_only_url_present():
    html = '<div class="konf-scroll-item" data-url="/media/x.m3u8"></div>'
    items = parse_konferans_showcase(html)
    assert len(items) == 1
    assert items[0]["title"] == "Medya"


def test_strip_tags_unescapes_and_collapses_whitespace():
    assert strip_tags("<b>Hello</b>&nbsp; <i>world</i>\n  &amp; co") == "Hello world & co"
    assert strip_tags("") == ""
    assert strip_tags(None) == ""
