import copy, unittest, moves as v
T = 1798811648
def S(): return dict(pay={'SRF': {'a': ['tokenProfile', 'processing', T]}, 'FART': {}}, boost={'SRF': {'x': [10, T]}, 'FART': {}}, active={'SRF': 10, 'FART': 0},
                     info=dict(picture='p', banner='b', links=['https://x.com/a']), camp={'c': ['Everyone!', 'awake', 73, 5, T]})
def ch(f): a, b = S(), S(); f(b); return v.compare(a, b)
class X(unittest.TestCase):
    def test_same_is_quiet(self): self.assertEqual(ch(lambda b: None), [])
    def test_paid(self): self.assertIn('DEX AD', ch(lambda b: b['pay']['SRF'].update(z=['tokenAd', 'approved', T]))[0])
    def test_status(self): self.assertIn('Now approved', ch(lambda b: b['pay']['SRF'].update(a=['tokenProfile', 'approved', T]))[0])
    def test_boost(self): self.assertEqual(ch(lambda b: (b['boost']['FART'].update(q=[50, T]), b['active'].update(FART=50))), ['⚡ FART BOOSTED +50\nPaid Fri 7:54 AM. 50 active now.'])
    def test_boost_end(self): self.assertIn('RAN OUT', ch(lambda b: b['active'].update(SRF=0))[0])
    def test_page(self): self.assertIn('Added https://t.me/b', ch(lambda b: b['info']['links'].append('https://t.me/b'))[0])
    def test_campaigns(self):
        o = ch(lambda b: b['camp'].update(d=['Find who farted https://bad.example ' + 'E' * 44, 'awake', 73, 0, T], c=['Everyone!', 'done', 73, 73, T]))
        self.assertEqual(len(o), 2); self.assertNotIn('bad.example', ''.join(o)); self.assertNotIn('E' * 44, ''.join(o))
    def test_failed_reads_are_quiet_and_kept(self):
        a, b = S(), dict(pay={'SRF': None, 'FART': None}, boost={'SRF': None, 'FART': None}, active={}, info=None, camp=None)
        self.assertEqual(v.compare(a, b), []); self.assertEqual(v.merge(a, copy.deepcopy(b)), S())
unittest.main()
