"""Run with: python -m unittest discover tests"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'app'))
import arr_client  # noqa: E402

CF = "Not a Custom Format upgrade for existing episode file(s). New: [] (0) do not improve on Existing: [] (10)"
QUALITY = "Not an upgrade for existing episode file(s). Existing quality: WEBDL-2160p. New Quality WEBDL-1080p."
MOVIE_QUALITY = "Not an upgrade for existing movie file. Existing quality: Bluray-2160p. New Quality Bluray-1080p."
TBA = "Episode has a TBA title and recently aired"


def find(files, **options):
    header = {'title': 'One or more episodes expected in this release were not imported', 'messages': []}
    record = {'downloadId': 'ABC', 'protocol': 'torrent', 'status': 'completed', 'trackedDownloadState': 'importBlocked',
              'statusMessages': [header] + [{'title': 'file.mkv', 'messages': messages} for messages in files]}
    with patch.object(arr_client, 'get_queue', return_value=[record]):
        return arr_client.find_not_upgrade_downloads(None, **options)


class NotUpgradeDownloadsTest(unittest.TestCase):
    def test_quality_rejection_needs_its_option(self):
        for message in (QUALITY, MOVIE_QUALITY):
            self.assertEqual(find([[message]]), {})
            self.assertEqual(find([[message]], custom_format=False, quality=True), {'abc': 'not a quality upgrade'})

    def test_tba_title_is_ignored_on_quality_rejected_files(self):
        self.assertEqual(find([[TBA, QUALITY], [TBA, QUALITY]], quality=True), {'abc': 'not a quality upgrade'})

    def test_file_waiting_only_for_its_title_keeps_the_download(self):
        self.assertEqual(find([[TBA, QUALITY], [TBA]], quality=True), {})

    def test_other_import_problem_keeps_the_download(self):
        self.assertEqual(find([[QUALITY], [QUALITY, "Sample"]], quality=True), {})

    def test_pack_with_both_rejections_needs_both_options(self):
        files = [[CF], [QUALITY], ["Episode file already imported at 12/24/2026"]]
        self.assertEqual(find(files), {})
        self.assertEqual(find(files, custom_format=False, quality=True), {})
        self.assertEqual(find(files, quality=True), {'abc': 'not a Custom Format upgrade / not a quality upgrade'})

    def test_custom_format_option_alone_is_unchanged(self):
        self.assertEqual(find([[CF]]), {'abc': 'not a Custom Format upgrade'})
        self.assertEqual(find([[TBA, CF]]), {})


if __name__ == '__main__':
    unittest.main()
