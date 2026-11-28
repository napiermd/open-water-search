"""Crew reply files: one per possible person, readable offline, with the handoff's pin, box and neighbours."""
import base64
import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

import crew_reply


def write_results(folder, message="Possible person 1."):
    """A results folder with one frame, two crops and two possible people last seen in that frame."""
    (folder / "frames").mkdir(parents=True)
    (folder / "crops").mkdir()
    Image.new("RGB", (60, 30), (30, 60, 70)).save(folder / "frames" / "second-00007.jpg")
    for number in (1, 2):
        Image.new("RGB", (24, 24), (200, 90, number)).save(folder / "crops" / f"second-00007-flag{number}.jpg")
    people = [dict(number=number, handoff_message=message if number == 1 else "Possible person 2.",
                   position=dict(frame="second-00007", x=x, y=10),
                   sightings=[dict(frame="second-00007", x=x, y=10, crop=f"crops/second-00007-flag{number}.jpg")])
              for number, x in ((1, 600), (2, 1500))]
    flags = [dict(crop="crops/second-00007-flag1.jpg", box=[580, 0, 620, 30]),
             dict(crop="crops/second-00007-flag2.jpg", box=[1480, 0, 1520, 30])]
    timeline = [dict(frame="second-00007", second=7, width=1920, height=1080, flags=flags)]
    return dict(possible_people=people, coverage_timeline=timeline)


def embedded(page):
    return json.loads(re.search(r'<script type="application/json" id="handoff-data">(.*?)</script>', page, re.S)[1])


class CrewReplyFile(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_each_possible_person_gets_a_file_with_its_pin_box_and_neighbours(self):
        record = write_results(self.folder)
        written = crew_reply.write_all(self.folder, record, "Imagery credit")
        self.assertEqual([path.name for path in written], ["handoff-1.html", "handoff-2.html"])
        page = written[0].read_text()
        self.assertEqual(embedded(page), dict(number=1, frame="second-00007", second=7, width=1920, height=1080,
                                              pin=[600, 10], box=[580, 0, 620, 30],
                                              others=[dict(number=2, pin=[1500, 10])], message="Possible person 1."))
        self.assertIn("Imagery credit", page)
        self.assertIn("0:07 · second-00007", page)

    def test_the_frame_and_crop_are_embedded_so_the_file_opens_offline(self):
        record = write_results(self.folder)
        page = crew_reply.render(self.folder, record, 2)
        images = re.findall(r'<img src="(data:image/jpeg;base64,[^"]+)"', page)
        self.assertEqual(len(images), 2)
        self.assertEqual(base64.b64decode(images[1].split(",")[1]),
                         (self.folder / "crops" / "second-00007-flag2.jpg").read_bytes())
        self.assertNotRegex(page, r'(src|href)="(https?:)?//')

    def test_embers_words_cannot_close_the_page_script_or_inject_markup(self):
        record = write_results(self.folder, message='Ember described it as "</script><b>x</b>".')
        page = crew_reply.render(self.folder, record, 1)
        self.assertEqual(page.count("</script>"), 2)
        self.assertEqual(embedded(page)["message"], 'Ember described it as "</script><b>x</b>".')
        self.assertIn("&lt;/script&gt;&lt;b&gt;x&lt;/b&gt;", page)

    def test_a_handoff_number_not_in_the_flight_is_refused(self):
        with self.assertRaises(ValueError):
            crew_reply.render(self.folder, write_results(self.folder), 3)


if __name__ == "__main__":
    unittest.main()

