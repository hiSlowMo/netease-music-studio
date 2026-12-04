"""Artist/album exploration, playlist organisation, and explainable recommendations."""
import base64
import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from unittest.mock import patch

from helpers import load_server, rpc_call, serve_local


def history_record(song_id, name, artist, plays=1, album='Album'):
    return {
        'playCount': plays,
        'song': {
            'id': song_id,
            'name': name,
            'ar': [{'name': artist}],
            'al': {'name': album},
        },
    }


class ArtistAlbumTest(unittest.TestCase):
    def setUp(self):
        self.s = load_server()

    def test_artist_and_album_exploration(self):
        def fake(path, data=None, method='POST'):
            if 'search/get' in path:
                return {'code': 200, 'result': {'artistCount': 1, 'artists': [{
                    'id': 7, 'name': 'Artist', 'alias': ['Alias'], 'albumSize': 3,
                    'musicSize': 12, 'picUrl': 'https://img.example/a.jpg',
                }]}}
            if 'artist/head/info/get' in path:
                return {'code': 200, 'data': {'artist': {
                    'id': 7, 'name': 'Artist', 'briefDesc': 'Profile',
                    'albumSize': 3, 'musicSize': 12, 'followed': True,
                }}}
            if 'artist/albums/7' in path:
                return {'code': 200, 'more': True, 'hotAlbums': [{
                    'id': 70, 'name': 'Album', 'size': 2, 'company': 'Label',
                    'publishTime': 1609459200000, 'artists': [{'name': 'Artist'}],
                }]}
            if 'album/70' in path:
                return {'code': 200, 'album': {
                    'id': 70, 'name': 'Album', 'size': 2, 'company': 'Label',
                    'description': 'Notes', 'publishTime': 1609459200000,
                    'artists': [{'name': 'Artist'}],
                }, 'songs': [
                    {'id': 1, 'name': 'One', 'ar': [{'name': 'Artist'}], 'dt': 61000,
                     'al': {'name': 'Album', 'publishTime': 1609459200000}, 'no': 1},
                    {'id': 2, 'name': 'Two', 'ar': [{'name': 'Artist'}], 'dt': 62000,
                     'al': {'name': 'Album', 'publishTime': 1609459200000}, 'no': 2},
                ]}
            if 'simiArtist' in path:
                return {'code': 200, 'artists': [{'id': 8, 'name': 'Similar', 'albumSize': 1}]}
            return {'code': 404}

        self.s.netease_request = fake
        self.s.netease_weapi = lambda *a, **kw: {'code': 404}

        search = self.s.search_artist({'query': 'Artist', 'limit': 5})
        self.assertEqual(search['artists'][0]['name'], 'Artist')
        self.assertEqual(search['artists'][0]['aliases'], ['Alias'])

        details = self.s.get_artist_details({'artist_id': 7})
        self.assertEqual(details['description'], 'Profile')
        self.assertTrue(details['followed'])

        albums = self.s.get_artist_albums({'artist_id': 7})
        self.assertEqual(albums['albums'][0]['publish_year'], '2021')
        self.assertTrue(albums['more'])

        album = self.s.get_album_details({'album_id': 70})
        self.assertEqual(album['track_count'], 2)
        self.assertTrue(album['publish_date'].startswith('2021-01-01'))

        songs = self.s.get_album_songs({'album_id': 70, 'limit': 1})
        self.assertEqual(songs['total'], 2)
        self.assertEqual(songs['songs'][0]['duration'], '1:01')
        self.assertIn('Showing 1 of 2', songs['note'])

        similar = self.s.get_artist_similar({'artist_id': 7})
        self.assertEqual(similar['similar'][0]['name'], 'Similar')

    def test_discovery_ids_are_validated(self):
        self.s.netease_request = lambda *a, **kw: {'code': 200}
        for func in (self.s.get_artist_details, self.s.get_artist_albums,
                     self.s.get_album_details, self.s.get_album_songs,
                     self.s.get_artist_similar):
            with self.subTest(func=func.__name__):
                field = 'album_id' if 'album' in func.__name__ else 'artist_id'
                self.assertIn('error', func({field: '../../bad'}))
        self.assertIn('error', self.s.search_artist({'query': None}))


class PlaylistOrganisationTest(unittest.TestCase):
    def setUp(self):
        self.s = load_server()
        self.s.get_uid = lambda: '1'
        self.snapshots = {
            9: [1, 2, 3, 4],
            10: [1, 2, 1, 3, 2],
            20: [1, 2],
            21: [2, 3, 4],
            22: [4, 5, 1],
        }
        self.writes = []
        self.s.write_call = lambda path, payload: self.writes.append((path, payload)) or {'code': 200}

        def fake(path, data=None, method='POST'):
            if 'playlist/detail' in path:
                pid = int(path.split('id=', 1)[1].split('&', 1)[0])
                return {'code': 200, 'playlist': {
                    'id': pid,
                    'name': f'P{pid}',
                    'userId': 1,
                    'trackCount': len(self.snapshots[pid]),
                    'trackIds': [{'id': song_id} for song_id in self.snapshots[pid]],
                }}
            return {'code': 404}

        self.s.netease_request = fake

    def test_rename_and_dedupe(self):
        renamed = self.s.rename_playlist({'playlist_id': 9, 'name': '  New name  '})
        self.assertNotIn('error', renamed)
        self.assertEqual(self.writes[-1], ('/playlist/update/name', {'id': '9', 'name': 'New name'}))

        deduped = self.s.dedupe_playlist({'playlist_id': 10})
        self.assertEqual(deduped['removed'], 2)
        self.assertEqual(deduped['duplicates'], [1, 2])
        self.assertEqual(json.loads(self.writes[-1][1]['trackIds']), [1, 2, 3])

    def test_move_sort_and_merge(self):
        moved = self.s.move_playlist_tracks({'playlist_id': 9, 'song_ids': '4,2', 'before_song_id': 1})
        self.assertNotIn('error', moved)
        self.assertEqual(json.loads(self.writes[-1][1]['trackIds']), [4, 2, 1, 3])

        self.s._song_details = lambda ids, *, strict=False: [
            {'id': 1, 'name': 'B', 'ar': [{'name': 'Z'}], 'al': {'name': 'X'}, 'publishTime': 1577836800000},
            {'id': 2, 'name': 'A', 'ar': [{'name': 'Y'}], 'al': {'name': 'Y'}, 'publishTime': 1609459200000},
            {'id': 3, 'name': 'C', 'ar': [{'name': 'X'}], 'al': {'name': 'Z'}, 'publishTime': 1546300800000},
            {'id': 4, 'name': 'D', 'ar': [{'name': 'W'}], 'al': {'name': 'W'}, 'publishTime': 1514764800000},
        ]
        sorted_playlist = self.s.sort_playlist_tracks({'playlist_id': 9, 'by': 'artist'})
        self.assertNotIn('error', sorted_playlist)
        self.assertEqual(json.loads(self.writes[-1][1]['trackIds']), [4, 3, 2, 1])

        merged = self.s.merge_playlists({'target_playlist_id': 20, 'source_playlist_ids': '21,22'})
        self.assertNotIn('error', merged)
        self.assertEqual(merged['added'], 3)
        self.assertEqual(merged['skipped_duplicates'], 3)
        self.assertEqual(json.loads(self.writes[-1][1]['trackIds']), [3, 4, 5])

    def test_move_rejects_invalid_anchor_and_missing_song(self):
        self.assertIn('error', self.s.move_playlist_tracks({
            'playlist_id': 9, 'song_ids': '1', 'before_song_id': 99}))
        self.assertIn('error', self.s.move_playlist_tracks({
            'playlist_id': 9, 'song_ids': '1,99'}))
        self.assertIn('error', self.s.move_playlist_tracks({
            'playlist_id': 9, 'song_ids': '1', 'before_song_id': 1}))
        self.assertEqual(self.writes, [])

    def test_delete_previews_then_requires_boolean_confirmation_and_ownership(self):
        registry = self.s.handle_rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        tool = next(tool for tool in registry['result']['tools'] if tool['name'] == 'delete_playlist')
        self.assertTrue(tool['annotations']['destructiveHint'])
        preview = self.s.delete_playlist({'playlist_id': 9})
        self.assertEqual(preview, {'status': 'confirmation_required', 'playlist_id': 9, 'name': 'P9'})
        self.assertIn('error', self.s.delete_playlist({'playlist_id': 9, 'confirm': 'true'}))
        self.s.get_uid = lambda: '2'
        self.assertIn('error', self.s.delete_playlist({'playlist_id': 9, 'confirm': True}))
        self.assertEqual(self.writes, [])
        self.s.get_uid = lambda: '1'
        deleted = self.s.delete_playlist({'playlist_id': 9, 'confirm': True})
        self.assertEqual(deleted['status'], 'deleted')
        self.assertEqual(self.writes, [('/playlist/remove', {'ids': '[9]'})])

    def test_playlist_writes_refuse_incomplete_or_invalid_snapshots(self):
        operations = (
            (self.s.reorder_playlist_tracks, {'playlist_id': 9, 'song_ids': '2,1'}),
            (self.s.dedupe_playlist, {'playlist_id': 9}),
            (self.s.move_playlist_tracks, {'playlist_id': 9, 'song_ids': '1'}),
            (self.s.sort_playlist_tracks, {'playlist_id': 9}),
            (self.s.merge_playlists, {'target_playlist_id': 9, 'source_playlist_ids': '21'}),
        )
        for playlist in (
            None,
            {'trackCount': 3, 'tracks': [{'id': 1}, {'id': 2}]},
            {'trackCount': 2, 'trackIds': [{'id': 1}, None], 'tracks': [{'id': 1}, {'id': 2}]},
            {'trackCount': 2, 'trackIds': [{'id': 1}, {'id': True}]},
            {'trackIds': [{'id': 1}, {'id': 2}]},
        ):
            for tool, args in operations:
                with self.subTest(tool=tool.__name__, playlist=playlist):
                    self.s.netease_request = lambda *args, **kwargs: {'code': 200, 'playlist': playlist}
                    self.assertIn('error', tool(args))
        self.assertEqual(self.writes, [])

    def test_sort_does_not_write_after_a_failed_metadata_batch(self):
        playlist_request = self.s.netease_request
        self.snapshots[9] = list(range(1, 502))

        def fake(path, data=None, method='POST'):
            if path == '/api/v3/song/detail':
                ids = json.loads(data['c'])
                if len(ids) == 500:
                    return {'code': 200, 'songs': [{'id': 1, 'name': 'One'}]}
                return {'code': -1}
            return playlist_request(path, data, method)

        self.s.netease_request = fake
        self.assertIn('error', self.s.sort_playlist_tracks({'playlist_id': 9}))
        self.assertEqual(self.writes, [])

    def test_merge_does_not_write_when_a_source_snapshot_is_partial(self):
        playlist_request = self.s.netease_request

        def fake(path, data=None, method='POST'):
            if path.endswith('id=22'):
                return {'code': 200, 'playlist': {'trackCount': 2, 'tracks': [{'id': 7}]}}
            return playlist_request(path, data, method)

        self.s.netease_request = fake
        out = self.s.merge_playlists({'target_playlist_id': 20, 'source_playlist_ids': '21,22'})
        self.assertIn('error', out)
        self.assertEqual(self.writes, [])

    def test_edit_rechecks_tracks_after_a_concurrent_add(self):
        sorting = threading.Event()
        added = threading.Event()

        def details(ids, *, strict=False):
            sorting.set()
            if not added.wait(3):
                raise AssertionError('Concurrent add did not complete')
            return [{'id': song_id, 'name': str(song_id)} for song_id in ids]

        def write(path, payload):
            self.writes.append(payload['op'])
            self.snapshots[9] += json.loads(payload['trackIds'])
            return {'code': 200}

        self.s._song_details = details
        self.s.write_call = write
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending_sort = pool.submit(self.s.sort_playlist_tracks, {'playlist_id': 9, 'by': 'title', 'descending': True})
            try:
                self.assertTrue(sorting.wait(3))
                self.assertNotIn('error', self.s.add_to_playlist({'playlist_id': 9, 'song_ids': '8'}))
            finally:
                added.set()
            result = pending_sort.result(timeout=3)
        self.assertIn('changed', result['detail']['error'])
        self.assertEqual(self.writes, ['add'])
        self.assertEqual(self.snapshots[9], [1, 2, 3, 4, 8])


class RecommendationTest(unittest.TestCase):
    def setUp(self):
        self.s = load_server()
        self.s.get_uid = lambda: '1'
        self.s.netease_eapi = lambda *args, **kwargs: {'code': 404}
        self.s.netease_weapi = lambda path, payload=None: {
            'code': 200,
            'weekData': [history_record(10, 'Seed', 'X', 9), history_record(11, 'Heard', 'X', 5)],
            'allData': [history_record(10, 'Seed', 'X', 20), history_record(11, 'Heard', 'X', 8)],
        }
        self.s.read_call = lambda *a, **kw: {
            'code': 200, 'data': {'list': [{'data': {'id': 13, 'name': 'Recent', 'ar': [{'name': 'R'}]}}]}}

        def fake(path, data=None, method='POST'):
            if 'song/like/get' in path:
                return {'code': 200, 'ids': [12]}
            if 'recommend/songs' in path:
                return {'code': 200, 'data': {'dailySongs': [
                    {'id': 20, 'name': 'Daily New', 'ar': [{'name': 'Y'}], 'al': {'name': 'D'}},
                    {'id': 11, 'name': 'Heard', 'ar': [{'name': 'X'}], 'al': {'name': 'H'}},
                    {'id': 12, 'name': 'Liked', 'ar': [{'name': 'X'}], 'al': {'name': 'L'}},
                ]}}
            if 'simiSong' in path:
                return {'code': 200, 'songs': [
                    {'id': 21, 'name': 'Similar New', 'artists': [{'name': 'Z'}], 'album': {'name': 'S'}},
                    {'id': 10, 'name': 'Seed', 'artists': [{'name': 'X'}], 'album': {'name': 'SeedAlbum'}},
                    {'id': 11, 'name': 'Heard', 'artists': [{'name': 'X'}], 'album': {'name': 'H'}},
                ]}
            return {'code': 404}

        self.s.netease_request = fake

    def test_recommendations_have_sources_reasons_and_filter_history(self):
        out = self.s.recommend_music({'limit': 10})
        self.assertNotIn('error', out)
        self.assertEqual(out['song_ids'], [21, 20])
        self.assertEqual(out['filtered']['already_heard'], 3)
        self.assertIn('X', out['top_artists'])
        self.assertEqual(out['seeds'][0]['id'], 10)
        similar = out['recommendations'][0]
        self.assertEqual(similar['sources'], ['similar'])
        self.assertIn('相似', similar['reason'])
        self.assertIn('Seed', similar['reason'])
        daily = out['recommendations'][1]
        self.assertEqual(daily['sources'], ['daily'])
        self.assertIn('今日私人推荐', daily['reason'])
        self.assertEqual(daily['history_status'], 'not_found')
        self.assertTrue(all(out['history_sources'].values()))

    def test_include_heard_and_validate_seed(self):
        out = self.s.recommend_music({'limit': 20, 'include_heard': True})
        self.assertNotIn('error', out)
        self.assertGreaterEqual(len(out['song_ids']), 4)
        self.assertIn(11, out['song_ids'])
        heard = next(item for item in out['recommendations'] if item['id'] == 11)
        self.assertIn('include_heard', heard['reason'])
        self.assertEqual(heard['history_status'], 'matched')
        self.assertIs(heard['heard_before'], True)
        self.assertIn('seed_song_id', self.s.recommend_music({'seed_song_id': '../../bad'}).get('error', ''))

    def test_missing_history_and_seed_details_still_return_similar_songs(self):
        self.s.netease_weapi = lambda *args, **kwargs: {'code': 503}
        self.s.read_call = lambda *args, **kwargs: {'code': 200, 'data': {'list': None}}
        calls = []

        def fake(path, data=None, method='POST'):
            calls.append(path)
            if 'simiSong?songid=99' in path:
                return {'code': 200, 'songs': [None, {'id': 22, 'name': 'Similar'}]}
            return {'code': 503}

        self.s.netease_request = fake
        result = self.s.recommend_music({'seed_song_id': 99})
        self.assertTrue(any('simiSong?songid=99' in path for path in calls))
        self.assertFalse(any(result['history_sources'].values()))
        self.assertEqual(result['song_ids'], [22])
        recommendation = result['recommendations'][0]
        self.assertEqual(recommendation['history_status'], 'unavailable')
        self.assertIsNone(recommendation['heard_before'])
        self.assertIn('指定歌曲 ID 99', recommendation['reason'])
        self.assertIn('记录当前不可用', recommendation['reason'])
        self.assertNotIn('未找到', recommendation['reason'])

    def test_partial_history_reports_which_sources_were_checked(self):
        self.s.read_call = lambda *args, **kwargs: {'code': 200, 'data': 123}
        result = self.s.recommend_music({})
        self.assertFalse(result['history_sources']['recent'])
        self.assertTrue(result['history_sources']['liked'])
        self.assertEqual(result['filtered']['already_heard'], 3)
        self.assertIn('已查询', result['recommendations'][0]['reason'])

    def test_guest_seed_does_not_treat_empty_guest_history_as_account_data(self):
        self.s.NETEASE_COOKIE = ''
        self.s.get_uid = lambda: None
        self.s.read_call = lambda *args, **kwargs: {'code': 200, 'data': {'list': []}}
        result = self.s.recommend_music({'seed_song_id': 99})
        self.assertFalse(any(result['history_sources'].values()))
        self.assertTrue(result['recommendations'])
        self.assertTrue(all(song['sources'] == ['similar'] for song in result['recommendations']))
        self.assertTrue(all(song['heard_before'] is None for song in result['recommendations']))

    def test_liked_seeds_and_metadata_profile(self):
        def metadata(path, payload):
            self.assertEqual(path, "/api/song/play/about/block/page")
            return {"code": 200, "data": {"blocks": [{
                "code": "SONG_PLAY_ABOUT_SONG_BASIC", "creatives": [
                    {"creativeType": "songTag", "resources": [
                        {"uiElement": {"mainTitle": {"title": "爵士"}}}]},
                    {"creativeType": "bpm", "uiElement": {"textLinks": [{"text": "98"}]}},
                ],
            }]}}

        self.s.netease_eapi = metadata
        result = self.s.recommend_music({})
        self.assertIn({"id": 12, "name": "?", "artists": "?", "source": "liked"}, result["seeds"])
        self.assertEqual(result["profile"]["styles"], {"爵士": 4})
        self.assertEqual(result["profile"]["tempo_bpm"]["median"], 98)
        self.assertTrue(any("红心歌曲" in item["reason"] for item in result["recommendations"]))

    def test_genre_only_uses_category_tracks(self):
        self.s._category_songs = lambda genre: [({"id": 20, "name": "A"}, "Jazz Mix"),
                                               ({"id": 11, "name": "B"}, "Jazz Mix")]
        result = self.s.recommend_music({"genre": "爵士"})
        self.assertEqual(result["song_ids"], [20])
        self.assertIn("爵士", result["recommendations"][0]["reason"])
        self.assertEqual(result["discovery_category"], "爵士")

    def test_filters_measured_host_history_and_target_tracks(self):
        with tempfile.TemporaryDirectory() as path:
            self.s.MUSIC_STATE = self.s.MusicState(os.path.join(path, "listening.sqlite"))
            self.s.MUSIC_STATE.record_play(1, "known", 20, 100, 15)
            self.s.MUSIC_STATE.record_play(2, "other-account", 21, 100, 15)
            self.s._lookup_uid = lambda: 1
            result = self.s.recommend_music({})
            self.assertEqual(result["song_ids"], [21])
            self.assertEqual(result["host_history"]["known_songs"], 1)
            result = self.s.recommend_music({}, exclude_ids=[21])
            self.assertEqual(result["song_ids"], [])
            self.assertEqual(result["filtered"]["already_in_target"], 1)

    def test_new_tools_are_registered_and_writes_are_gated(self):
        names = {tool['name'] for tool in self.s.TOOLS}
        self.assertEqual(names, set(self.s.TOOL_DISPATCH))
        write_names = {
            'rename_playlist', 'delete_playlist', 'dedupe_playlist',
            'move_playlist_tracks', 'sort_playlist_tracks', 'merge_playlists',
        }
        self.assertTrue(write_names.issubset(self.s.WRITE_TOOLS))
        old = self.s.READ_ONLY
        self.s.READ_ONLY = True
        try:
            for name in write_names:
                self.assertIsNotNone(self.s.tool_permission_error(name, None))
        finally:
            self.s.READ_ONLY = old


class PlaylistMediaTest(unittest.TestCase):
    def setUp(self):
        self.core = load_server()
        self.core.get_uid = lambda: 1
        self.core._playlist_details = lambda playlist_id: ({
            "id": playlist_id, "name": "test", "userId": 1, "trackCount": 1, "trackIds": [{"id": 2}],
        }, None)

    def test_cover_upload_through_mcp(self):
        writes = []
        image = b"\xff\xd8\xfffixture"

        def allocate(path, payload):
            self.assertEqual(path, "/nos/token/alloc")
            self.assertEqual(payload["bucket"], "yyimgs")
            return {"code": 200, "result": {
                "docId": "123", "objectKey": "Y292ZXI=/123", "token": "fixture credential",
            }}

        def upload(core, request):
            self.assertEqual(request.full_url.split("?")[0], "https://nosup-hz1.127.net/yyimgs/Y292ZXI=/123")
            self.assertEqual(request.get_header("X-nos-token"), "fixture credential")
            self.assertIsNone(request.get_header("Cookie"))
            self.assertEqual(request.data, image)
            return io.BytesIO(json.dumps(receipt).encode())

        self.core.netease_weapi = allocate
        self.core.write_call = lambda path, body: writes.append((path, body)) or {"code": 200}
        server = self.core.ThreadedHTTPServer(("127.0.0.1", 0), self.core.MCPHandler)
        with patch("playlist_cover._image_request", upload), serve_local(server) as port:
            for receipt in ({"code": 200}, {"requestId": "fixture", "offset": len(image)}):
                result, failed = rpc_call(port, "update_playlist_cover", {
                    "playlist_id": 10, "image_base64": base64.b64encode(image).decode(),
                })
                self.assertFalse(failed, result)
                self.assertEqual(result["cover_image_id"], 123)
        self.assertEqual(writes, [("/playlist/cover/update", {"id": "10", "coverImgId": "123"})] * 2)

    def test_cover_rejects_unsafe_upload_allocations(self):
        image = base64.b64encode(b"\xff\xd8\xfffixture").decode()
        invalid = [("../123", "fixture credential"), ("Y292ZXI=/123", "fixture\r\ncredential")]
        with patch("playlist_cover._image_request") as upload:
            for object_key, credential in invalid:
                with self.subTest(object_key=object_key):
                    self.core.netease_weapi = lambda path, payload: {"code": 200, "result": {
                        "docId": "123", "objectKey": object_key, "token": credential,
                    }}
                    result = self.core.update_playlist_cover({"playlist_id": 10, "image_base64": image})
                    self.assertIn("invalid image upload allocation", result["error"])
            upload.assert_not_called()

    def test_cover_rejects_incomplete_upload(self):
        self.core.netease_weapi = lambda path, payload: {"code": 200, "result": {
            "docId": "123", "objectKey": "Y292ZXI=/123", "token": "fixture credential",
        }}
        image = base64.b64encode(b"\xff\xd8\xfffixture").decode()
        with patch("playlist_cover._image_request", return_value=io.BytesIO(b'{"code":200,"offset":3}')), \
                patch.object(self.core, "write_call") as write:
            result = self.core.update_playlist_cover({"playlist_id": 10, "image_base64": image})
        self.assertIn("did not confirm the image upload", result["error"])
        write.assert_not_called()

    def test_cover_rejects_external_url_and_non_owner(self):
        with patch.object(self.core, "upload_image") as upload:
            args = {"playlist_id": 10, "image_url": "https://example.com/image.jpg"}
            self.assertIn("NetEase cover CDN", self.core.update_playlist_cover(args)["error"])
            self.core.get_uid = lambda: 99
            self.assertIn("belongs", self.core.update_playlist_cover(args)["error"])
            upload.assert_not_called()

    def test_save_selected_recommendations_dedupes_and_returns_partial_target(self):
        writes = []
        self.core.write_call = lambda path, body: writes.append((path, body)) or {"code": 200}
        result = self.core.save_recommendations({"playlist_id": 10, "song_ids": [2, 3, 3, 4]})
        self.assertEqual(result["added"], 2)
        self.assertEqual(json.loads(writes[0][1]["trackIds"]), [3, 4])
        self.core.create_playlist = lambda params: {"playlist_id": 20} if params["privacy"] == 10 else {}
        self.core.write_call = lambda path, body: {"code": -1}
        result = self.core.save_recommendations({"name": "Test", "song_ids": [5]})
        self.assertEqual(result["playlist_id"], 20)
        self.assertIn("error", result)


class TimedLyricsTest(unittest.TestCase):
    def setUp(self):
        self.core = load_server()

    def test_paged_lrc_and_translation(self):
        self.core.netease_request = lambda *args, **kwargs: {
            "code": 200, "lrc": {"lyric": "[offset:+100]\n[00:01.00]first\n[00:02.00]second"},
            "tlyric": {"lyric": "[00:02.10]第二句"},
        }
        page = self.core.get_timed_lyrics({"song_id": 1, "offset": 1, "limit": 1})
        self.assertEqual(page["timing"], "line")
        self.assertEqual(page["lines"], [{"start_ms": 2100, "text": "second", "translation": "第二句"}])
        self.assertEqual(page["total"], 2)
        self.assertIsNone(page["next_offset"])

    def test_theme_matches_are_deduped_and_seed_excluded(self):
        def search(path, **kwargs):
            self.assertIn("type=1006", path)
            return {"code": 200, "result": {"songCount": 2, "songs": [
                {"id": 1, "name": "Seed"},
                {"id": "2", "name": "Other", "lyrics": {"txt": "Test phrase"}},
            ]}}

        self.core.netease_request = search
        result = self.core.find_lyrics_by_theme({
            "theme": "Test", "keywords": ["phrase", "phrase"], "seed_song_id": 1,
        })
        self.assertEqual([item["id"] for item in result["songs"]], [2])
        self.assertEqual(len(result["songs"][0]["matches"]), 2)


class ListeningReportTest(unittest.TestCase):
    def test_unavailable_source_is_a_tool_error(self):
        core = load_server()
        core._recent_plays = lambda *args: {"code": 301}
        result = core.call_tool("get_listening_report", {"source": "netease_recent"})
        self.assertTrue(result["isError"])

    def test_period_comparison_keeps_netease_snapshot_distinct_from_listening_duration(self):
        core = load_server({"NETEASE_TZ_OFFSET": "8"})
        december = datetime(2026, 11, 30, 18, tzinfo=timezone.utc).timestamp()
        november = datetime(2026, 11, 1, 1, tzinfo=timezone.utc).timestamp()
        prior_song = {"id": 1, "name": "old", "ar": [{"name": "A"}], "dt": 123000}
        current_song = {"id": 2, "name": "new", "ar": [{"name": "B"}], "dt": 122000}
        core._recent_plays = lambda limit: {"code": 200, "data": {"list": [
            {"playTime": int(december * 1000), "data": current_song},
            {"playTime": december + 1, "data": current_song},
            {"playTime": november, "data": prior_song},
            {"playTime": "invalid", "data": prior_song},
        ]}}
        core.MUSIC_METADATA.get_many = lambda server, ids: {2: {"styles": ["爵士"]}}
        result = core.get_listening_report({"period": "month", "date": "2026-12", "source": "netease_recent"})
        snapshot = result["sources"]["netease_recent"]
        self.assertEqual(snapshot["coverage"]["timestamps_missing"], 1)
        self.assertFalse(snapshot["coverage"]["complete_period"])
        self.assertEqual(snapshot["current"]["observations"], 2)
        self.assertEqual(snapshot["current"]["by_hour"][2], 2)
        self.assertEqual(snapshot["current"]["repeated_songs"][0]["song_id"], 2)
        self.assertEqual(snapshot["current"]["style_distribution"][0]["share"], 1)
        self.assertIsNone(snapshot["current"]["observed_playback_seconds"])
        self.assertEqual(snapshot["artist_share_change"][0]["name"], "A")
        self.assertEqual(snapshot["previous"]["unclassified_style_observations"], 1)


class SocialTest(unittest.TestCase):
    def test_public_profile_and_playlist_search(self):
        core = load_server()

        def public(path, **kwargs):
            if "type=1002" in path:
                return {"code": 200, "result": {"userprofileCount": 1, "userprofiles": [
                    {"userId": 7, "nickname": "Guest"}]}}
            rows = [{"id": 25, "privacy": 0, "name": "Public"},
                    {"id": 26, "privacy": 10, "name": "Private"}]
            if "type=1000" in path:
                return {"code": 200, "result": {"playlistCount": 2, "playlists": rows}}
            self.assertIn("uid=7", path)
            self.assertEqual(core.current_cookie(), "")
            return {"code": 200, "playlist": rows}

        core.netease_request = public
        self.assertEqual(core.search_users({"query": "Guest"})["users"][0]["user_id"], 7)
        self.assertEqual(len(core.search_playlists({"query": "Mix"})["playlists"]), 1)
        self.assertEqual(core.get_user_public_playlists({"user_id": 7})["playlists"][0]["playlist_id"], 25)

    def test_writes_use_the_selected_target_and_are_scope_gated(self):
        core = load_server()
        calls = []
        core.write_call = lambda path, body: calls.append((path, body)) or {"code": 200}
        core.netease_eapi = lambda path, body: calls.append((path, body)) or {
            "code": 200, "comment": {"commentId": 77},
        }
        self.assertFalse(core.follow_user({"user_id": 7, "follow": False})["following"])
        self.assertTrue(core.follow_artist({"artist_id": 8})["following"])
        self.assertFalse(core.subscribe_playlist({"playlist_id": 9, "subscribe": False})["subscribed"])
        self.assertEqual(core.share_music({
            "resource_type": "playlist", "resource_id": 9, "user_id": 7,
        })["status"], "shared")
        self.assertEqual(core.post_comment({
            "resource_type": "song", "resource_id": 5, "text": " Test ",
        })["comment_id"], 77)
        self.assertEqual(calls, [
            ("/user/delfollow/7", {}),
            ("/artist/sub", {"artistId": "8", "artistIds": "[8]"}),
            ("/playlist/unsubscribe", {"id": "9"}),
            ("/api/msg/private/send", {"type": "playlist", "id": "9", "msg": "", "userIds": "[7]"}),
            ("/api/resource/comments/add", {"threadId": "R_SO_4_5", "content": "Test"}),
        ])
        read = {"kind": "oauth", "scopes": ["netease.read"]}
        for name in ("follow_user", "follow_artist", "subscribe_playlist", "share_music", "post_comment"):
            self.assertTrue(core.call_tool(name, {}, read)["isError"])
        self.assertEqual(len(calls), 5)


if __name__ == '__main__':
    unittest.main()
