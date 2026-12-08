"""Core tools and crypto. No network: NetEase calls are replaced with fakes."""
import json
import os
import threading
import unittest

from helpers import load_server


class CryptoTest(unittest.TestCase):
    def setUp(self):
        self.s = load_server()

    def test_aes_block_matches_fips197(self):
        rks = self.s._expand_key(bytes(range(16)))
        out = bytes(self.s._encrypt_block(list(bytes.fromhex('00112233445566778899aabbccddeeff')), rks))
        self.assertEqual(out.hex(), '69c4e0d86a7b0430d8cdb78070b4c55a')

    def test_eapi_matches_reference_implementation(self):
        # Reference value produced by Node's crypto (aes-128-ecb) with the same inputs.
        expected = ('6E4330E883BF6CFF05B9097AD729A4561410EB53BCFA26F342976D596502675F4370AE03D9228133'
                    'D8A3DCB0FDD7988F9B1225E215B37AFB24350DB88AD541088AA4DD0EE6B9F90792EE2BAD8B5EA7C2'
                    'E6EDD15794F366CCE8CA9A1D5C3395A875741AA0B8D6E94190905327510D2568FB9F9A617E778886'
                    '114A459E08ED7B327A10D1F07B4A20DA107581564D033F1E')
        got = self.s.eapi_encrypt('/api/listen/together/heartbeat', {'roomId': 'r1', 'songId': '42', 'progress': 1000})
        self.assertEqual(got['params'], expected)

    def test_weapi_shape(self):
        out = self.s.weapi_encrypt({'a': 1})
        self.assertEqual(len(out['encSecKey']), 256)
        self.assertTrue(out['params'])


def record(name, artist, plays, album='A', sid=1):
    return {'playCount': plays, 'score': 100, 'song': {'id': sid, 'name': name, 'ar': [{'name': artist}], 'al': {'name': album}}}


class ToolTest(unittest.TestCase):
    def setUp(self):
        self.s = load_server()
        self.s.get_uid = lambda: '1'

    def test_play_history_shows_play_count_not_score(self):
        self.s.netease_weapi = lambda path, payload=None: {'code': 200, 'weekData': [record('Song', 'Singer', 7)]}
        out = self.s.get_play_history({})
        self.assertIn('plays: 7', out['history'][0])

    def test_listening_profile_aggregates(self):
        records = [record('a', 'X', 5, 'Al1', 1), record('b', 'X', 3, 'Al2', 2), record('c', 'Y', 4, 'Al1', 3)]
        out = self.s.summarise_play_records(records, top_n=2)
        self.assertEqual(out['total_plays'], 12)
        self.assertEqual(out['top_artists'], ['X (8 plays)', 'Y (4 plays)'])
        self.assertEqual(out['top_albums'][0], 'Al1 (9 plays)')
        self.assertTrue(out['top_songs'][0].startswith('a - X'))

    def test_reorder_refuses_incomplete_list(self):
        self.s.netease_request = lambda path, data=None, method='POST': {
            'code': 200, 'playlist': {'trackCount': 3, 'trackIds': [{'id': 1}, {'id': 2}, {'id': 3}]}}
        writes = []
        self.s.write_call = lambda path, payload: writes.append(payload) or {'code': 200}
        out = self.s.reorder_playlist_tracks({'playlist_id': 9, 'song_ids': '3,1'})
        self.assertIn('error', out)
        self.assertEqual(out['missing'], [2])
        out = self.s.reorder_playlist_tracks({'playlist_id': 9, 'song_ids': '3,1,1,2'})
        self.assertEqual(out['duplicates'], [1])
        self.assertEqual(writes, [])
        out = self.s.reorder_playlist_tracks({'playlist_id': 9, 'song_ids': '3,1,2'})
        self.assertNotIn('error', out)
        self.assertEqual(json.loads(writes[0]['trackIds']), [3, 1, 2])

    def test_search_keeps_valid_rows_and_distinguishes_empty_results(self):
        for payload, expected in (
            ({'songs': [None, {}, {'id': 1, 'name': 'Song', 'artists': [None]}]}, ['1. Song -  (ID:1)']),
            ({'songs': []}, []),
            ({'songCount': 0}, []),
            ({'songs': [None]}, None),
            ({'songs': {'invalid': True}}, None),
        ):
            with self.subTest(payload=payload):
                self.s.netease_request = lambda *args, **kwargs: {'code': 200, 'result': payload}
                result = self.s.call_tool('search_song', {'query': 'Song'})
                body = json.loads(result['content'][0]['text'])
                if expected is None:
                    self.assertTrue(result['isError'])
                    self.assertIn('Invalid search response', body['error'])
                else:
                    self.assertEqual(body['results'], expected)

    def test_write_fallback_handles_unknown_outcomes(self):
        legacy_calls = []
        self.s.netease_request = lambda *args: legacy_calls.append(args) or {'code': -1, 'error': 'timeout'}
        for response in (None, {'code': []}, {'code': -1}, {'code': 504, 'http_status': 504}):
            with self.subTest(response=response):
                self.s.netease_weapi = lambda *args: response
                self.assertIn('outcome unknown', self.s.write_call('/playlist/create', {})['hint'])
        self.assertEqual(legacy_calls, [])
        self.s.netease_weapi = lambda *args: {'code': 404}
        result = self.s.write_call('/playlist/create', {})
        self.assertIn('outcome unknown', result['hint'])
        self.assertEqual(len(legacy_calls), 1)

    def test_playlist_songs_uses_track_ids_for_big_playlists(self):
        def fake(path, data=None, method='POST'):
            if 'playlist/detail' in path:
                return {'code': 200, 'playlist': {'name': 'P', 'trackIds': [{'id': i} for i in (1, 2, 3)],
                                                  'tracks': [{'id': 1, 'name': 's1', 'ar': []}]}}
            ids = [c['id'] for c in json.loads(data['c'])]
            return {'code': 200, 'songs': [{'id': i, 'name': f's{i}', 'ar': [{'name': 'z'}]} for i in reversed(ids)]}
        self.s.netease_request = fake
        out = self.s.get_playlist_songs({'playlist_id': 5})
        self.assertEqual(out['total'], 3)
        self.assertEqual([line.split('. ')[1].split(' -')[0] for line in out['songs']], ['s1', 's2', 's3'])

    def test_private_text(self):
        self.assertEqual(self.s._private_text(json.dumps({'msg': 'hi'})), 'hi')
        self.assertIn('song: X', self.s._private_text(json.dumps({'msg': '', 'song': {'name': 'X', 'id': 1}})))
        self.assertEqual(self.s._private_text(json.dumps({'nativeUrl': 'orpheus://listenTogether?roomId=1'})),
                         '[Listen Together invitation]')

    def test_send_private_message_validates(self):
        self.assertIn('error', self.s.send_private_message({'user_id': 1, 'text': ' '}))
        self.assertIn('error', self.s.send_private_message({'user_id': 1, 'text': 'x' * 501}))
        sent = []
        self.s.netease_eapi = lambda path, payload=None: sent.append((path, payload)) or {'code': 200}
        self.assertNotIn('error', self.s.send_private_message({'user_id': 12, 'text': 'hello'}))
        self.assertEqual(sent[0], ('/api/msg/private/send', {'type': 'text', 'msg': 'hello', 'userIds': '[12]'}))

    def test_every_tool_is_registered(self):
        names = [t['name'] for t in self.s.TOOLS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), set(self.s.TOOL_DISPATCH))

    def test_netease_redirect_handler_blocks_untrusted_origins(self):
        import urllib.error
        import urllib.request
        handler = self.s._NetEaseRedirectHandler()
        base_req = urllib.request.Request('https://music.163.com/api/test', headers={'Cookie': 'MUSIC_U=secret'})
        for trusted in ('https://music.163.com/other', 'https://interface.music.163.com/eapi/x',
                        'https://interface3.music.163.com/api/y'):
            self.assertTrue(self.s._trusted_netease_url(trusted))
            redirected = handler.redirect_request(base_req, None, 302, 'Found', {}, trusted)
            self.assertEqual(redirected.full_url, trusted)
        for untrusted in ('https://evil.example/steal', 'http://music.163.com/downgrade',
                          'https://music.163.com.evil.example/a', 'https://music.163.com@evil.example/a',
                          'https://music.163.com:8443/a', 'file:///etc/passwd'):
            self.assertFalse(self.s._trusted_netease_url(untrusted))
            with self.assertRaises(urllib.error.URLError):
                handler.redirect_request(base_req, None, 302, 'Found', {}, untrusted)
            with self.assertRaises(urllib.error.URLError):
                self.s._netease_urlopen(urllib.request.Request(untrusted, headers={'Cookie': 'MUSIC_U=secret'}))

    def test_id_validation_prevents_path_traversal_and_query_injection(self):
        calls = []
        self.s.netease_request = lambda *a, **kw: calls.append((a, kw)) or {'code': 200}
        for bad in ('../../song/like?trackId=1&like=true', '1&extra=1', '0', -5, '\u00b2'):
            self.assertIn('error', self.s.get_artist_hot_songs({'artist_id': bad}))
            self.assertIn('error', self.s.get_playlist_songs({'playlist_id': bad}))
            self.assertIn('error', self.s.get_song_lyrics({'song_id': bad}))
            self.assertIn('error', self.s.like_song({'song_id': bad}))
            self.assertIn('error', self.s.reorder_playlist_tracks({'playlist_id': bad, 'song_ids': '1'}))
            self.assertIn('error', self.s.get_song_comments({'song_id': bad}))
            self.assertIn('error', self.s.get_similar_songs({'song_id': bad}))
            self.assertIn('error', self.s.get_private_radar({'playlist_id': bad}))
        self.assertIn('error', self.s.get_song_details({'song_ids': '1,../../bad'}))
        self.assertEqual(calls, [])

    def test_list_my_playlists_uses_shared_uid_lookup(self):
        self.s.get_uid = lambda: '42'
        seen = {}
        def fake(path, data=None, method='POST'):
            seen['path'] = path
            return {'code': 200, 'playlist': [
                {'id': 1, 'name': 'Mine', 'trackCount': 3, 'creator': {'userId': 42}},
                {'id': 2, 'name': 'Saved', 'trackCount': 5, 'creator': {'userId': 99}},
            ]}
        self.s.netease_request = fake
        out = self.s.list_my_playlists({})
        self.assertIn('uid=42', seen['path'])
        self.assertIn('(mine)', out['playlists'][0])
        self.assertIn('(collected)', out['playlists'][1])

    def test_account_switch_and_cookie_override_isolate_caches(self):
        s = load_server()
        s.NETEASE_UID = ''
        s.NETEASE_COOKIE = 'MUSIC_U=account_a; __csrf=csrf_a'
        s.netease_weapi = lambda path, payload=None: {
            'code': 200,
            'account': {'id': 101 if 'account_a' in s.current_cookie() else (202 if 'account_b' in s.current_cookie() else 303)},
        }
        s.netease_request = lambda path, data=None, method='POST': {
            'code': 200,
            'data': [{'url': f'http://cdn.example/{s.current_cookie().split("=")[1].split(";")[0]}.mp3',
                      'br': 128000, 'size': 100, 'type': 'mp3', 'level': 'standard'}],
        }
        self.assertEqual(s.get_uid(), '101')
        resolved_a = s.resolve_song_url(42)
        self.assertEqual(resolved_a['url'], 'http://cdn.example/account_a.mp3')
        self.assertNotIn('generation', resolved_a)
        with s.using_cookie('MUSIC_U=other_account'):
            self.assertEqual(s.get_uid(), '303')
            self.assertEqual(s.resolve_song_url(42)['url'], 'http://cdn.example/other_account.mp3')
        # Primary caches were not polluted by using_cookie.
        self.assertEqual(s.get_uid(), '101')
        self.assertEqual(s.resolve_song_url(42)['url'], 'http://cdn.example/account_a.mp3')
        # Hot-reloading the primary cookie invalidates all per-account caches and stale NETEASE_UID.
        import recommender
        old_uid_env = os.environ.get('NETEASE_UID')
        try:
            s.NETEASE_UID = '101'
            os.environ['NETEASE_UID'] = '101'
            s._VERIFIED_ACCOUNT['identity'] = (s._COOKIE_GENERATION, 9e9, 101)
            s._LYRIC_CACHE[42] = (s._COOKIE_GENERATION, 9e9, {'lines': []})
            recommender._OWNED_LIBRARY_CACHE[(s._COOKIE_GENERATION, '101')] = (9e9, (set(), {}, {}, True))
            recommender._LIKED_DETAILS_CACHE[(s._COOKIE_GENERATION, '101', 1, (1,), (1,))] = (9e9, {})
            s.apply_netease_cookie('MUSIC_U=account_b; __csrf=csrf_b', persist=False)
            self.assertEqual(s.NETEASE_UID, '')
            self.assertNotIn('NETEASE_UID', os.environ)
            self.assertEqual(s._VERIFIED_ACCOUNT, {})
            self.assertEqual(s._LYRIC_CACHE, {})
            self.assertEqual(recommender._OWNED_LIBRARY_CACHE, {})
            self.assertEqual(recommender._LIKED_DETAILS_CACHE, {})
            self.assertEqual(s.get_uid(), '202')
            self.assertEqual(s.resolve_song_url(42)['url'], 'http://cdn.example/account_b.mp3')
        finally:
            if old_uid_env is None:
                os.environ.pop('NETEASE_UID', None)
            else:
                os.environ['NETEASE_UID'] = old_uid_env

    def test_uid_lookup_retries_outside_the_cookie_lock(self):
        s = load_server()
        s.NETEASE_UID = ''
        s.NETEASE_COOKIE = "MUSIC_U=account_a"
        calls = []

        def fake_lookup():
            if not calls:
                calls.append("first")
                s.apply_netease_cookie("MUSIC_U=account_b; __csrf=csrf_b", persist=False)
                return "101"
            calls.append("second")
            s.build_cookie_header()  # must acquire the cookie lock without deadlocking
            return "202"

        s._lookup_uid = fake_lookup
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault("uid", s.get_uid()), daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive(), "get_uid deadlocked after a concurrent cookie change")
        self.assertEqual(result.get("uid"), "202")
        self.assertEqual(calls, ["first", "second"])

    def test_write_tool_validation_and_null_safety(self):
        writes = []
        self.s.write_call = lambda *a, **kw: writes.append((a, kw)) or {'code': 200}
        self.s.netease_eapi = lambda *a, **kw: writes.append((a, kw)) or {'code': 200}
        self.s.netease_weapi = lambda *a, **kw: writes.append((a, kw)) or {'code': 200}
        self.assertIn('error', self.s.create_playlist({'name': '   '}))
        self.assertIn('error', self.s.create_playlist({'name': None}))
        self.assertIn('error', self.s.create_playlist({'name': 'ok', 'privacy': 5}))
        self.assertIn('error', self.s.create_playlist({'name': 'ok', 'privacy': True}))
        self.assertIn('error', self.s.add_to_playlist({'playlist_id': -1, 'song_ids': '1'}))
        self.assertIn('error', self.s.add_to_playlist({'playlist_id': 1, 'song_ids': '1,bad'}))
        self.assertIn('error', self.s.remove_from_playlist({'playlist_id': 0, 'song_ids': '1'}))
        self.assertIn('error', self.s.remove_from_playlist({'playlist_id': 1, 'song_ids': True}))
        self.assertIn('error', self.s.update_playlist_description({'playlist_id': 'bad', 'description': 'x'}))
        self.assertIn('error', self.s.send_private_message({'user_id': 12, 'text': None}))
        self.assertIn('error', self.s.send_private_message({'user_id': -3, 'text': 'hi'}))
        self.assertIn('error', self.s.get_private_messages({'user_id': 'abc'}))
        self.assertEqual(writes, [])

    def test_null_safe_reads_and_bounded_pagination(self):
        self.assertIn('error', self.s.search_song({'query': None}))
        self.assertIn('error', self.s.play_music({'query': None}))
        self.s.netease_request = lambda path, data=None, method='POST': {
            'code': 200, 'lrc': None, 'tlyric': None,
            'songs': [{'id': 1, 'name': 'Instrumental', 'ar': []}],
            'ids': [1, 2],
        }
        lyrics = self.s.get_song_lyrics({'song_id': 1})
        self.assertEqual((lyrics['lyrics'], lyrics['translation']), ('', None))
        artist = self.s.get_artist_hot_songs({'artist_id': 1})
        self.assertEqual(artist['artist'], '?')
        liked = self.s.get_liked_songs({'offset': True, 'limit': 'bad', 'details': False})
        self.assertEqual((liked['offset'], liked['limit']), (0, 100))
        # NetEase can return {"name": null} for artists on uploaded/uncredited tracks.
        self.s.netease_request = lambda path, data=None, method='POST': {
            'code': 200,
            'playlist': {'name': 'Mix', 'trackIds': [{'id': 9}],
                         'tracks': [{'id': 9, 'name': None, 'ar': [{'id': 0, 'name': None}, None]}]},
        }
        pl = self.s.get_playlist_songs({'playlist_id': 9})
        self.assertEqual(pl['songs'], ['1. ? - ? (ID:9)'])


if __name__ == '__main__':
    unittest.main()
