import math
import unittest

import shelters


class ShelterClientTests(unittest.TestCase):
    def test_itm_round_trip_tel_aviv(self):
        lon, lat = 34.7818, 32.0853
        x, y = shelters._WGS84_TO_ITM.transform(lon, lat)
        self.assertTrue(150000 < x < 220000)
        self.assertTrue(620000 < y < 700000)
        lon2, lat2 = shelters._ITM_TO_WGS84.transform(x, y)
        self.assertAlmostEqual(lon, lon2, places=5)
        self.assertAlmostEqual(lat, lat2, places=5)

    def test_parse_itm_centroid(self):
        x, y = shelters._WGS84_TO_ITM.transform(34.7818, 32.0853)
        payload = {"data": [{"entities": [{"objectId": 7, "centroid": [x, y]}]}]}
        result = shelters._parse_govmap_shelters(payload)
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0]["lon"], 34.7818, places=4)
        self.assertAlmostEqual(result[0]["lat"], 32.0853, places=4)
        self.assertEqual(result[0]["source"], "govmap")

    def test_parse_web_mercator_centroid(self):
        lon, lat = 34.7818, 32.0853
        x = lon * 20037508.34 / 180
        y = math.log(math.tan((90 + lat) * math.pi / 360)) / (math.pi / 180)
        y = y * 20037508.34 / 180
        payload = {"features": [{"id": "abc", "centroid": [x, y]}]}
        result = shelters._parse_govmap_shelters(payload)
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0]["lon"], lon, places=4)
        self.assertAlmostEqual(result[0]["lat"], lat, places=4)

    def test_parse_geojson_point(self):
        payload = {
            "results": [{
                "id": 1,
                "geometry": {"type": "Point", "coordinates": [34.7818, 32.0853]},
            }]
        }
        result = shelters._parse_govmap_shelters(payload)
        self.assertEqual(result[0]["source"], "govmap")
        self.assertAlmostEqual(result[0]["lon"], 34.7818, places=5)

    def test_overpass_query_is_bomb_shelter_specific(self):
        query = shelters._overpass_query([(34.7818, 32.0853)])
        self.assertIn('"shelter_type"="bomb_shelter"', query)
        self.assertIn('"bunker_type"="bomb_shelter"', query)
        self.assertNotIn('["amenity"="shelter"](around:', query)


if __name__ == "__main__":
    unittest.main()
