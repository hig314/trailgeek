import json
import math
import tempfile

from django.contrib.auth.models import Group, User
from django.contrib.gis.geos import LineString, MultiLineString, Polygon
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings

from .gpx import GpxError, parse_gpx
from .management.commands.import_dem_catalog import ensure_context_rows, import_catalog
from .models import Alignment, DemSource, Leg, Project, Trail, Track, Visibility

# A short climb on Alpine Ridge above Grewingk Glacier, in the test lidar area.
GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="unit test" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><name>Alpine Ridge test</name><trkseg>
    <trkpt lat="59.6200" lon="-151.1900"><ele>120.0</ele><time>2026-07-01T18:00:00Z</time></trkpt>
    <trkpt lat="59.6210" lon="-151.1890"><ele>140.5</ele><time>2026-07-01T18:05:00Z</time></trkpt>
    <trkpt lat="59.6220" lon="-151.1880"><ele>135.0</ele><time>2026-07-01T18:10:00Z</time></trkpt>
    <trkpt lat="59.6230" lon="-151.1870"><ele>160.0</ele><time>2026-07-01T18:15:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""

CATALOG = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [[[-151.3, 59.55], [-151.0, 59.55], [-151.0, 59.7], [-151.3, 59.7], [-151.3, 59.55]]]},
            "properties": {
                "id": "grewingk_2021", "title": "Grewingk 2021 lidar", "year": 2021, "region": "Kenai Peninsula",
                "product": "DTM", "source": "Test", "source_url": None, "horizontal_crs": "EPSG:6334",
                "vertical_datum": None, "native_res_m": 0.5, "min_zoom": 8, "max_zoom": 17,
                "bounds": [-151.3, 59.55, -151.0, 59.7], "coverage_km2": 42.0, "z_min": 0, "z_max": 900,
                "cog_url": "https://lidar.landslidescience.org/cog/grewingk_2021.tif",
                "pmtiles_url": "https://lidar.landslidescience.org/pmtiles/grewingk_2021.pmtiles",
                "tiles_url": None, "slope_url": None, "slope_tiles_url": None, "slope_step": None,
                "fill_mode": None, "notes": "",
            },
        }
    ],
}


def tile_xy(lon, lat, z):
    n = 2 ** z
    x = int((lon + 180) / 360 * n)
    lat_r = math.radians(lat)
    y = int((1 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2 * n)
    return x, y


def make_trail(slug="alpine-ridge", visibility=Visibility.PUBLIC, owner=None, **kw):
    line = LineString((-151.19, 59.62), (-151.18, 59.63), srid=4326)
    return Trail.objects.create(
        slug=slug, name=slug.replace("-", " ").title(), geom=MultiLineString(line, srid=4326),
        visibility=visibility, owner=owner, **kw,
    )


class SmokeTests(TestCase):
    def test_home_renders_map(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'id="map"')
        self.assertContains(r, "core/js/map.js")

    def test_healthz_reports_postgis(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["postgis"])

    def test_sign_in_and_out_land_on_the_map(self):
        User.objects.create_user("u", password="pw")
        r = self.client.post("/accounts/login/", {"username": "u", "password": "pw"})
        self.assertEqual((r.status_code, r["Location"]), (302, "/"))
        r = self.client.post("/accounts/logout/")
        self.assertEqual((r.status_code, r["Location"]), (302, "/"))

    def test_sign_in_returns_to_the_view_it_was_chosen_from(self):
        """base.html's Sign in link carries the page address, hash and all, as
        ?next=; the redirect has to hand the hash back whole, since the map's
        view (camera, basemap, selection) lives there."""
        User.objects.create_user("u", password="pw")
        view = "/#map=13.2/59.4912/-151.3405/40/75&bm=topo&sh=p&t3d=1&project=tutka-tusk"
        r = self.client.post("/accounts/login/", {"username": "u", "password": "pw", "next": view})
        self.assertEqual((r.status_code, r["Location"]), (302, view))
        self.client.post("/accounts/logout/")
        # Somewhere else entirely is refused, and the map is the fallback.
        r = self.client.post("/accounts/login/", {"username": "u", "password": "pw", "next": "https://example.com/#map=1/0/0"})
        self.assertEqual((r.status_code, r["Location"]), (302, "/"))
        self.assertContains(self.client.get("/"), "data-tg-signin")

    def test_init_groups_is_idempotent(self):
        call_command("init_groups")
        call_command("init_groups")
        self.assertEqual(
            set(Group.objects.values_list("name", flat=True)),
            {"data_users", "trail_editors", "site_admins"},
        )
        self.assertTrue(Group.objects.get(name="site_admins").permissions.filter(codename="change_page").exists())
        self.assertTrue(Group.objects.get(name="trail_editors").permissions.filter(codename="add_track").exists())


class ModelTests(TestCase):
    def test_trail_length_is_computed_in_metres(self):
        t = make_trail()
        # ~0.56 km east and ~1.1 km north at 59.6°N.
        self.assertGreater(t.length_m, 1200)
        self.assertLess(t.length_m, 1300)

    def test_alignment_length_and_str(self):
        p = Project.objects.create(slug="ram", name="Ram Valley")
        a = Alignment.objects.create(project=p, name="A")
        Leg.objects.create(alignment=a, order=0, geom=LineString((-149.5, 61.3), (-149.495, 61.3), srid=4326))
        Leg.objects.create(alignment=a, order=1, kind="existing", geom=LineString((-149.495, 61.3), (-149.49, 61.3), srid=4326))
        a.rebuild_from_legs()
        self.assertAlmostEqual(a.length_m, 536, delta=10)
        self.assertEqual(len(a.geom.coords), 3)          # the shared joint is written once
        self.assertEqual(str(a), "Ram Valley: A")
        self.assertEqual(p.effective_settings()["sample_spacing"], "5 ft")


class GpxTests(TestCase):
    def test_parse_points_elevation_and_time(self):
        g = parse_gpx(GPX)
        self.assertEqual(g["name"], "Alpine Ridge test")
        self.assertEqual(len(g["points"]), 4)
        lon, lat, ele, t = g["points"][1]
        self.assertEqual((lon, lat, ele), (-151.189, 59.621, 140.5))
        self.assertEqual(t.isoformat(), "2026-07-01T18:05:00+00:00")
        self.assertEqual(g["device"], "unit test")

    def test_route_without_namespace_is_accepted(self):
        g = parse_gpx(b'<gpx><rte><rtept lat="1" lon="2"/><rtept lat="1.1" lon="2"/></rte></gpx>')
        self.assertEqual(len(g["points"]), 2)
        self.assertIsNone(g["points"][0][2])

    def test_bad_input(self):
        with self.assertRaises(GpxError):
            parse_gpx(b"not xml")
        with self.assertRaises(GpxError):
            parse_gpx(b'<gpx><trk><trkseg><trkpt lat="1" lon="2"/></trkseg></trk></gpx>')


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class UploadTests(TestCase):
    def setUp(self):
        call_command("init_groups", verbosity=0)
        self.editor = User.objects.create_user("ed", password="pw")
        self.editor.groups.add(Group.objects.get(name="trail_editors"))
        self.viewer = User.objects.create_user("vi", password="pw")

    def upload(self, **extra):
        return self.client.post(
            "/tracks/upload/",
            {"file": SimpleUploadedFile("ridge.gpx", GPX), "visibility": "public", **extra},
        )

    def test_anonymous_is_sent_to_login(self):
        r = self.client.get("/tracks/upload/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/accounts/login/", r["Location"])

    def test_non_editor_is_forbidden(self):
        self.client.login(username="vi", password="pw")
        self.assertEqual(self.client.get("/tracks/upload/").status_code, 403)

    def test_editor_creates_track(self):
        self.client.login(username="ed", password="pw")
        r = self.upload()
        self.assertEqual(r.status_code, 302)
        t = Track.objects.get()
        self.assertEqual(r["Location"], f"/#track={t.pk}")
        self.assertEqual(t.name, "Alpine Ridge test")
        self.assertEqual(t.owner, self.editor)
        self.assertTrue(t.has_elevation)
        self.assertEqual(t.point_count, 4)
        self.assertEqual(t.geom.coords[0][2], 120.0)
        self.assertAlmostEqual(t.climb_m, 45.5)
        self.assertAlmostEqual(t.descent_m, 5.5)
        self.assertEqual(t.times, [0, 300, 600, 900])
        self.assertEqual(t.taken_at.isoformat(), "2026-07-01T18:00:00+00:00")
        self.assertTrue(t.original.name.endswith("ridge.gpx"))
        # The original comes back untouched.
        r = self.client.get(f"/tracks/{t.pk}/download/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(b"".join(r.streaming_content), GPX)

    def test_bad_file_reports_error(self):
        self.client.login(username="ed", password="pw")
        r = self.client.post("/tracks/upload/", {"file": SimpleUploadedFile("x.gpx", b"<gpx/>"), "visibility": "public"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Could not read this GPX")
        self.assertEqual(Track.objects.count(), 0)


class ApiAndTileTests(TestCase):
    def setUp(self):
        call_command("init_groups", verbosity=0)
        self.owner = User.objects.create_user("own", password="pw")
        self.other = User.objects.create_user("oth", password="pw")
        self.data_user = User.objects.create_user("du", password="pw")
        self.data_user.groups.add(Group.objects.get(name="data_users"))
        self.public = make_trail("public-trail")
        self.private = make_trail("private-trail", Visibility.PRIVATE, owner=self.owner)
        self.gated = make_trail("gated-trail", Visibility.GATED)
        self.track = Track.objects.create(
            name="t", geom=LineString((-151.19, 59.62, 100), (-151.18, 59.63, 150), srid=4326),
            has_elevation=True, trail=self.public, visibility=Visibility.PUBLIC,
        )
        self.project = Project.objects.create(slug="p", name="P", visibility=Visibility.PRIVATE, owner=self.owner)
        self.alignment = Alignment.objects.create(project=self.project, name="A1")
        Leg.objects.create(alignment=self.alignment, order=0, kind="new",
                           geom=LineString((-151.19, 59.62), (-151.18, 59.63), srid=4326))
        self.alignment.rebuild_from_legs()

    def test_trail_api_respects_visibility(self):
        r = self.client.get("/api/trails/public-trail.geojson")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/geo+json")
        f = r.json()
        self.assertEqual(f["geometry"]["type"], "MultiLineString")
        self.assertEqual(f["properties"]["tracks"][0]["id"], self.track.pk)
        self.assertEqual(self.client.get("/api/trails/private-trail.geojson").status_code, 404)
        self.assertEqual(self.client.get("/api/trails/gated-trail.geojson").status_code, 404)
        self.client.login(username="du", password="pw")
        self.assertEqual(self.client.get("/api/trails/gated-trail.geojson").status_code, 200)
        self.assertEqual(self.client.get("/api/trails/private-trail.geojson").status_code, 404)
        self.client.login(username="own", password="pw")
        self.assertEqual(self.client.get("/api/trails/private-trail.geojson").status_code, 200)

    def test_track_api_has_3d_coordinates(self):
        f = self.client.get(f"/api/tracks/{self.track.pk}.geojson").json()
        self.assertEqual(f["geometry"]["coordinates"][1][2], 150.0)
        self.assertTrue(f["properties"]["has_elevation"])
        self.assertEqual(f["properties"]["trail"]["slug"], "public-trail")

    def test_alignment_api_follows_project_visibility(self):
        url = f"/api/alignments/{self.alignment.pk}.geojson"
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.login(username="oth", password="pw")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.project.members.add(self.other)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.login(username="own", password="pw")
        self.assertEqual(self.client.get(url).json()["properties"]["project"]["slug"], "p")

    def test_tile_contains_public_but_not_private(self):
        z = 13
        x, y = tile_xy(-151.185, 59.625, z)
        r = self.client.get(f"/tiles/trails/{z}/{x}/{y}.mvt")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/vnd.mapbox-vector-tile")
        self.assertIn(b"public-trail", r.content)
        self.assertNotIn(b"private-trail", r.content)
        self.assertNotIn(b"gated-trail", r.content)
        self.assertIn(b"tracks", r.content)
        self.assertNotIn(b"A1", r.content)          # alignment in a private project
        # An empty tile elsewhere is fine and small.
        x2, y2 = tile_xy(-149.9, 61.2, z)
        self.assertEqual(self.client.get(f"/tiles/trails/{z}/{x2}/{y2}.mvt").content, b"")
        # Out-of-range coordinates are rejected.
        self.assertEqual(self.client.get("/tiles/trails/3/0/0.mvt").status_code, 404)

    def test_tile_for_owner_includes_private(self):
        self.client.login(username="own", password="pw")
        z = 13
        x, y = tile_xy(-151.185, 59.625, z)
        r = self.client.get(f"/tiles/trails/{z}/{x}/{y}.mvt")
        self.assertIn(b"private-trail", r.content)
        self.assertIn(b"A1", r.content)


class DemCatalogTests(TestCase):
    def test_import_upserts_and_disables(self):
        ensure_context_rows()
        self.assertEqual(DemSource.objects.filter(kind="context").count(), 2)
        s = import_catalog(CATALOG)
        self.assertEqual((s["created"], s["updated"], s["disabled"]), (1, 0, 0))
        d = DemSource.objects.get(slug="grewingk_2021")
        self.assertEqual(d.kind, "lidar")
        self.assertEqual(d.max_zoom, 17)
        self.assertTrue(d.footprint.contains(Polygon.from_bbox((-151.2, 59.6, -151.1, 59.65))))
        self.assertEqual(d.pmtiles_url, CATALOG["features"][0]["properties"]["pmtiles_url"])
        # Second run updates in place; a survey missing from the catalogue is disabled, not deleted.
        stale = DemSource.objects.create(slug="old_survey", title="Old", kind="lidar")
        s = import_catalog(CATALOG)
        self.assertEqual((s["created"], s["updated"], s["disabled"]), (0, 1, 1))
        stale.refresh_from_db()
        self.assertFalse(stale.enabled)
        self.assertTrue(DemSource.objects.get(slug="terrarium").enabled)

    def test_baked_context_member_becomes_a_context_row(self):
        ctx = {"id": "ctx_3dep", "title": "USGS 3DEP 1/3 arc-second context", "min_zoom": 5, "max_zoom": 13,
               "pmtiles_url": "https://lidar.landslidescience.org/pmtiles/ctx_3dep.pmtiles",
               "tiles_url": "https://tiles.example/ctx_3dep/{z}/{x}/{y}.png?v=abc"}
        s = import_catalog({**CATALOG, "context": ctx})
        self.assertEqual(s["context"], "ctx_3dep")
        d = DemSource.objects.get(slug="ctx_3dep")
        self.assertEqual((d.kind, d.encoding, d.min_zoom, d.max_zoom), ("context", "mapbox", 5, 13))
        self.assertEqual(d.tiles_url, ctx["tiles_url"])
        # Re-import without tile URLs updates in place; the lidar sweep leaves context rows alone.
        s = import_catalog({**CATALOG, "context": {**ctx, "tiles_url": None}})
        d.refresh_from_db()
        self.assertEqual((d.tiles_url, d.enabled), ("", True))
        self.assertEqual(import_catalog(CATALOG)["context"], None)
        self.assertTrue(DemSource.objects.get(slug="ctx_3dep").enabled)

    def test_command_reads_a_file_and_api_serves_it(self):
        with tempfile.NamedTemporaryFile("w", suffix=".geojson", delete=False) as fh:
            json.dump(CATALOG, fh)
        call_command("import_dem_catalog", file=fh.name, verbosity=0)
        r = self.client.get("/api/dems.geojson")
        self.assertEqual(r.status_code, 200)
        ids = {f["properties"]["id"] for f in r.json()["features"]}
        self.assertIn("grewingk_2021", ids)
        self.assertIn("terrarium", ids)
        self.assertNotIn("usgs3dep", ids)      # disabled by default
        # Gated surveys are hidden from anonymous visitors.
        DemSource.objects.filter(slug="grewingk_2021").update(gated=True)
        ids = {f["properties"]["id"] for f in self.client.get("/api/dems.geojson").json()["features"]}
        self.assertNotIn("grewingk_2021", ids)


class GpxWriteTests(TestCase):
    def test_write_round_trips_and_carries_names_and_colour(self):
        from .gpx import write_gpx
        body = write_gpx("Plan", [{"name": "A 1 new", "coords": [(-151.19, 59.62), (-151.18, 59.63, 12.0)],
                                   "color": "Red", "desc": "preferred"}],
                         [{"name": "A start", "lon": -151.19, "lat": 59.62, "sym": "Flag, Green"}])
        text = body.decode()
        self.assertTrue(text.startswith('<?xml version="1.0" encoding="UTF-8"?>'))
        self.assertIn("<name>A 1 new</name>", text)
        self.assertIn("<gpxx:DisplayColor>Red</gpxx:DisplayColor>", text)
        self.assertIn('<wpt lat="59.6200000" lon="-151.1900000">', text)
        parsed = parse_gpx(body)
        self.assertEqual(parsed["name"], "A 1 new")
        self.assertEqual(parsed["points"][1][2], 12.0)
        self.assertEqual(parsed["device"], "trailgeek.org")


class ImporterTests(TestCase):
    def write(self, features):
        f = tempfile.NamedTemporaryFile("w", suffix=".geojson", delete=False)
        json.dump({"type": "FeatureCollection", "features": features}, f)
        f.close()
        return f.name

    def test_priority_words_and_numbers(self):
        from .importers import parse_priority
        self.assertEqual(parse_priority("Preferred"), 1)
        self.assertEqual(parse_priority(" alternate "), 2)
        self.assertEqual(parse_priority("Future"), 3)
        self.assertEqual(parse_priority("2"), 2)
        self.assertEqual(parse_priority(None), 1)
        self.assertEqual(parse_priority("whatever"), 1)

    def test_class_and_notes_become_priority_and_notes(self):
        from .importers import import_alignments
        path = self.write([
            {"type": "Feature", "properties": {"Name": "Lagoon Bypass Trail", "Class": "Preferred", "Notes": "ST109 in KBSP plan"},
             "geometry": {"type": "LineString", "coordinates": [[-151.40, 59.40], [-151.39, 59.41]]}},
            {"type": "Feature", "properties": {"Name": "Link option B", "Class": "Alternate", "Notes": None},
             "geometry": {"type": "LineString", "coordinates": [[-151.39, 59.41], [-151.38, 59.42]]}},
            {"type": "Feature", "properties": {"Name": "Backdoor loop connection", "Class": "Future"},
             "geometry": {"type": "LineString", "coordinates": [[-151.38, 59.42], [-151.36, 59.43]]}},
        ])
        rep = import_alignments(path, project_name="Tutka Tusk", evaluate=False)
        self.assertEqual(rep.created, 3)
        by_name = {a.name: a for a in Alignment.objects.all()}
        self.assertEqual(by_name["Lagoon Bypass Trail"].priority, 1)
        self.assertEqual(by_name["Lagoon Bypass Trail"].notes, "ST109 in KBSP plan")
        self.assertEqual(by_name["Link option B"].priority, 2)
        self.assertEqual(by_name["Link option B"].notes, "")
        self.assertEqual(by_name["Backdoor loop connection"].priority_label, "future")
        self.assertEqual(rep.project.slug, "tutka-tusk")
        self.assertEqual(rep.project.visibility, Visibility.PRIVATE)
        # Re-import updates in place and keeps the count.
        rep2 = import_alignments(path, project=rep.project, evaluate=False)
        self.assertEqual((rep2.created, rep2.updated), (0, 3))
        self.assertEqual(Alignment.objects.count(), 3)


class FieldExportTests(TestCase):
    def setUp(self):
        call_command("init_groups", verbosity=0)
        self.owner = User.objects.create_user("own", password="pw")
        self.other = User.objects.create_user("oth", password="pw")
        self.programme = Project.objects.create(slug="backdoor", name="Backdoor Trail", owner=self.owner)
        self.project = Project.objects.create(slug="tusk", name="Tutka Tusk", visibility=Visibility.PRIVATE,
                                              owner=self.owner, parent=self.programme)
        self.a = Alignment.objects.create(project=self.project, name="Tusk preferred", priority=1, trailhead="Lagoon")
        Leg.objects.create(alignment=self.a, order=0, kind="existing", name="Lagoon Bypass",
                           geom=LineString((-151.40, 59.40), (-151.39, 59.41), srid=4326))
        Leg.objects.create(alignment=self.a, order=1, kind="new",
                           geom=LineString((-151.39, 59.41), (-151.38, 59.42), srid=4326))
        self.a.rebuild_from_legs()
        self.b = Alignment.objects.create(project=self.project, name="Link B", priority=2, parent=self.a)
        Leg.objects.create(alignment=self.b, order=0, kind="new",
                           geom=LineString((-151.39, 59.41), (-151.37, 59.41), srid=4326))
        self.b.rebuild_from_legs()
        self.track = Track.objects.create(name="scout 1", project=self.project, owner=self.owner,
                                          visibility=Visibility.PRIVATE,
                                          geom=LineString((-151.40, 59.40, 10), (-151.39, 59.41, 20), srid=4326))

    def test_alignment_gpx_has_a_track_per_leg_and_joint_waypoints(self):
        url = f"/api/alignments/{self.a.pk}.gpx"
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.login(username="own", password="pw")
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/gpx+xml")
        self.assertIn('filename="tutka-tusk-tusk-preferred.gpx"', r["Content-Disposition"])
        text = r.content.decode()
        self.assertEqual(text.count("<trk>"), 2)
        self.assertIn("<name>Tusk preferred 1 Lagoon Bypass</name>", text)
        self.assertIn("<name>Tusk preferred 2 new construction</name>", text)
        self.assertIn("<gpxx:DisplayColor>Red</gpxx:DisplayColor>", text)
        self.assertEqual(text.count("<wpt "), 3)  # start, jct 1, end
        self.assertIn("<name>Tusk preferred jct 1</name>", text)
        self.assertIn("from Lagoon", text)

    def test_project_gpx_and_geojson(self):
        self.client.login(username="own", password="pw")
        twin = Alignment.objects.create(project=self.project, name="Link B", priority=2)
        Leg.objects.create(alignment=twin, order=0, kind="new",
                           geom=LineString((-151.39, 59.41), (-151.37, 59.40), srid=4326))
        twin.rebuild_from_legs()
        r = self.client.get("/api/projects/tusk.gpx")
        self.assertEqual(r.status_code, 200)
        text = r.content.decode()
        self.assertEqual(text.count("<trk>"), 4)
        self.assertIn("<gpxx:DisplayColor>Blue</gpxx:DisplayColor>", text)
        self.assertIn("<name>Link B</name>", text)
        self.assertIn("<name>Link B (2)</name>", text)  # a repeated name is made distinct
        # Link B and the twin start where leg 1 of the preferred ends: one flag, joined names.
        self.assertEqual(text.count("<wpt "), 5)
        self.assertIn("<name>Tusk preferred jct 1 / Link B start / Link B (2) start</name>", text)
        twin.delete()
        r = self.client.get("/api/projects/tusk.geojson")
        self.assertEqual(r.status_code, 200)
        fc = r.json()
        self.assertEqual(len(fc["features"]), 3)
        props = {f["properties"]["name"]: f["properties"] for f in fc["features"]}
        self.assertEqual(props["Link B"]["class"], "alternate")
        self.assertEqual(props["Tusk preferred 1 Lagoon Bypass"]["kind"], "existing")
        self.assertEqual(props["Tusk preferred 2 new construction"]["leg"], 2)
        # Not visible to a stranger.
        self.client.login(username="oth", password="pw")
        self.assertEqual(self.client.get("/api/projects/tusk.gpx").status_code, 404)
        self.assertEqual(self.client.get("/api/projects/tusk.geojson").status_code, 404)

    def test_project_zip_has_one_gpx_per_alignment(self):
        import io
        import zipfile
        self.assertEqual(self.client.get("/api/projects/tusk.zip").status_code, 404)
        self.client.login(username="own", password="pw")
        r = self.client.get("/api/projects/tusk.zip")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/zip")
        self.assertIn('filename="tusk-gpx.zip"', r["Content-Disposition"])
        z = zipfile.ZipFile(io.BytesIO(r.content))
        self.assertEqual(sorted(z.namelist()),
                         ["01_preferred_tusk-preferred.gpx", "02_alternate_link-b.gpx", "README.txt", "tusk_all.gpx"])
        one = z.read("01_preferred_tusk-preferred.gpx").decode()
        self.assertEqual(one.count("<trk>"), 2)
        self.assertEqual(parse_gpx(z.read("02_alternate_link-b.gpx"))["name"], "Link B")
        self.assertEqual(z.read("tusk_all.gpx").decode().count("<trk>"), 3)

    def test_public_child_does_not_name_a_private_parent(self):
        self.project.visibility = Visibility.PUBLIC
        self.project.save()
        self.programme.visibility = Visibility.PRIVATE
        self.programme.save()
        d = self.client.get("/api/projects/tusk.json").json()   # anonymous
        self.assertEqual(d["project"]["parents"], [])
        self.assertEqual(self.client.get("/api/projects/tusk.zip").status_code, 200)
        self.client.login(username="own", password="pw")
        self.assertEqual(self.client.get("/api/projects/tusk.json").json()["project"]["parents"][0]["slug"], "backdoor")

    def test_project_list_shows_public_projects_to_anyone(self):
        self.project.visibility = Visibility.PUBLIC
        self.project.save()
        self.programme.visibility = Visibility.PRIVATE
        self.programme.save()
        d = self.client.get("/api/projects/").json()   # anonymous
        self.assertEqual([(p["slug"], p["can_edit"], p["alignments"], p["parent"]) for p in d["projects"]],
                         [("tusk", False, 2, None)])   # the private parent is not named
        self.assertFalse(d["can_create"])
        self.client.login(username="own", password="pw")
        d = self.client.get("/api/projects/").json()
        self.assertEqual([(p["slug"], p["can_edit"]) for p in d["projects"]], [("backdoor", True), ("tusk", True)])
        self.assertEqual([p["parent"] for p in d["projects"]], [None, "backdoor"])

    def test_project_json_carries_hierarchy_and_tracks(self):
        self.client.login(username="own", password="pw")
        d = self.client.get("/api/projects/tusk.json").json()
        self.assertEqual(d["project"]["parents"], [{"slug": "backdoor", "name": "Backdoor Trail"}])
        self.assertEqual(d["project"]["gpx_url"], "/api/projects/tusk.gpx")
        self.assertEqual([t["name"] for t in d["tracks"]], ["scout 1"])
        d = self.client.get("/api/projects/backdoor.json").json()
        self.assertEqual(d["project"]["children"], [{"slug": "tusk", "name": "Tutka Tusk"}])
        # The private child is not listed for a stranger, and the track API names the project.
        self.client.login(username="oth", password="pw")
        self.assertEqual(self.client.get("/api/projects/backdoor.json").json()["project"]["children"], [])
        self.client.login(username="own", password="pw")
        self.assertEqual(self.client.get(f"/api/tracks/{self.track.pk}.geojson").json()["properties"]["project"]["slug"], "tusk")

    def test_upload_can_attach_a_project(self):
        editor = User.objects.create_user("ed", password="pw")
        editor.groups.add(Group.objects.get(name="trail_editors"))
        self.client.login(username="ed", password="pw")
        # A project the editor cannot see is refused by the form.
        r = self.client.post("/tracks/upload/", {"file": SimpleUploadedFile("r.gpx", GPX), "visibility": "public",
                                                 "project": self.project.pk})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Track.objects.filter(owner=editor).count(), 0)
        self.project.members.add(editor)
        r = self.client.post("/tracks/upload/", {"file": SimpleUploadedFile("r.gpx", GPX), "visibility": "public",
                                                 "project": self.project.pk})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Track.objects.get(owner=editor).project, self.project)


class PasswordResetTests(TestCase):
    def test_link_on_login_page_and_full_reset_flow(self):
        from django.core import mail
        User.objects.create_user("hig", email="hig@example.org", password="old-pw-1234")
        self.assertContains(self.client.get("/accounts/login/"), "/accounts/password_reset/")
        self.assertEqual(self.client.get("/accounts/password_reset/").status_code, 200)
        # An unknown address gets the same answer as a known one (no account enumeration) and no mail.
        r = self.client.post("/accounts/password_reset/", {"email": "nobody@example.org"})
        self.assertRedirects(r, "/accounts/password_reset/done/")
        self.assertEqual(len(mail.outbox), 0)
        r = self.client.post("/accounts/password_reset/", {"email": "hig@example.org"})
        self.assertRedirects(r, "/accounts/password_reset/done/")
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.subject, "Reset your trailgeek password")
        self.assertIn('account "hig"', msg.body)
        link = next(line for line in msg.body.splitlines() if "/accounts/reset/" in line).strip()
        path = link.split("testserver", 1)[1]
        r = self.client.get(path)  # Django redirects to a session-backed URL and shows the form there
        self.assertEqual(r.status_code, 302)
        r = self.client.post(r["Location"], {"new_password1": "a-long-new-password", "new_password2": "a-long-new-password"})
        self.assertRedirects(r, "/accounts/reset/done/")
        self.assertTrue(self.client.login(username="hig", password="a-long-new-password"))
        self.assertFalse(self.client.login(username="hig", password="old-pw-1234"))
        # The link is spent.
        self.assertContains(self.client.get(path), "expired")
