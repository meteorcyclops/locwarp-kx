"""Non-consuming parser/geometry regressions. No phone or WDA session."""
import sys,tempfile,unittest
from pathlib import Path
from PIL import Image,ImageDraw

sys.path[:0]=[str(Path(__file__).parents[2]/'scripts'),str(Path(__file__).parents[1])]
from petal_catalog_probe import (_default_count_roi,_narrow_count_roi,_clear_frame_witnesses,_confirm_selected_header,_merge_count,parse_catalog,_build_slot,
                                 _safe_gutter,_scrollbar_evidence,_visible_grid_rows,
                                 _label_cell_roi,_label_line_for_slot,_apply_label_refinement,_slot_count)

ACCEPTANCE_DIR=Path('/Users/USER/locwarp-fixtures/kx269-device-acceptance')

def label(name,col,y):
    return dict(text=name,confidence=1,x=(.2,.5,.8)[col]-.08,y=y-.01,width=.16,height=.02)

class CatalogProbeTests(unittest.TestCase):
    def test_visible_selected_badge_requires_independent_header_agreement(self):
        import copy
        baseline = {'valid':True, 'selected':'white',
                    'header_identity':{'state':'verified','selected':'white'},
                    'cards':{'white':{'count':2,'confidence':1,'count_status':'observed',
                                      'count_confirmed':False}},
                    'slots':[{'name':'white'}]}
        menu = {'selected':'white','header_remaining':2,'header_roi_remaining':2,
                'header_roi_confidence':1,'header_conflict':False}
        result = copy.deepcopy(baseline)
        _confirm_selected_header(result, menu)
        self.assertTrue(result['cards']['white']['count_confirmed'])
        self.assertEqual(result['cards']['white']['count_source'], 'badge_and_selected_header')
        for patch in ({'selected':'yellow'}, {'header_roi_confidence':.5},
                      {'header_roi_remaining':None}, {'header_conflict':True}):
            result = copy.deepcopy(baseline)
            _confirm_selected_header(result, {**menu, **patch})
            self.assertFalse(result['cards']['white']['count_confirmed'])
        result = copy.deepcopy(baseline)
        result['cards']['white'].update(count=None, confidence=0)
        _confirm_selected_header(result, menu)
        self.assertIsNone(result['cards']['white']['count'])
        result = copy.deepcopy(baseline)
        _confirm_selected_header(result, {**menu,'header_remaining':3,'header_roi_remaining':3})
        self.assertEqual(result['cards']['white']['count_status'], 'conflict')
        self.assertIsNone(result['cards']['white']['count'])

    def test_blank_refinement_retains_only_same_frame_numeric_witness(self):
        for last, expected in ((2, 'confirmed'), (3, 'conflict')):
            card = dict(count=2, confidence=1, count_confirmed=False,
                        count_status='observed', count_candidates=[2])
            _merge_count(card, {}, None, 0)
            self.assertIsNone(card['count'])
            self.assertFalse(card['count_confirmed'])
            _merge_count(card, {}, last, 1)
            self.assertEqual(card['count_status'], expected)
            if last == 2:
                self.assertEqual(card['count'], 2)
                self.assertTrue(card['count_confirmed'])
            else:
                self.assertIsNone(card['count'])
                self.assertEqual(card['count_candidates'], [2,3])
                _merge_count(card, {}, 3, 1)
                self.assertEqual(card['count_status'], 'conflict')
        fresh = dict(count=None, confidence=0, count_status='unread')
        _merge_count(fresh, {}, 2, 1)
        self.assertFalse(fresh['count_confirmed'])  # No previous-frame witness.

    def test_badge_roi_is_full_left_top_width_height(self):
        self.assertEqual(_default_count_roi(.70,0),[.20+.005,.70-.070,.140,.040])
        for col in range(3):
            x,y,w,h=_default_count_roi(.94,col)
            self.assertLess(x+w,1);self.assertLess(y+h,1)
            self.assertLess(w,.15);self.assertLess(h,.1)

    def test_narrow_badge_retains_digit_field_and_witnesses_do_not_escape_frame(self):
        for col in range(3):
            wide = _default_count_roi(.7, col)
            narrow = _narrow_count_roi({'column':col, 'row_y':.7})
            self.assertEqual(narrow, (wide[0], wide[1], .110, wide[3]))
            self.assertLess(narrow[0]+narrow[2], wide[0]+wide[2])
        card = dict(count=2, _count_witnesses=[(2,1)])
        slot = dict(count=2, _count_witnesses=[(2,1)])
        catalog = {'cards':{'white':card}, 'slots':[slot]}
        _clear_frame_witnesses(catalog)
        self.assertNotIn('_count_witnesses', card)
        self.assertNotIn('_count_witnesses', slot)
        self.assertEqual(card['count'], 2)

    def test_long_label_cells_are_separate_and_complete(self):
        cells=[_label_cell_roi({'column':col,'row_y':.7}) for col in range(3)]
        self.assertEqual([round(c[0],3) for c in cells],[.05,.35,.65])
        for previous,current in zip(cells,cells[1:]):
            self.assertLessEqual(previous[0]+previous[2],current[0]+1e-8)
        item=label('白色週年紀念玫瑰',0,.7)
        item.update(x=.055,width=.28)
        self.assertIsNotNone(_label_line_for_slot({'lines':[item]},{'column':0,'row_y':.7}))
        self.assertIsNone(_label_line_for_slot({'lines':[item,label('黃色週年紀念玫瑰',1,.7)]},{'column':0,'row_y':.7}))
        item['confidence']=.5
        self.assertIsNone(_label_line_for_slot({'lines':[item]},{'column':0,'row_y':.7}))

    def test_disagreeing_long_label_does_not_silently_rename(self):
        wrong='紅色鸚鵡鬱金君'
        slot={'name':wrong,'row_y':.7,'column':2,'state':'read'}
        catalog={'cards':{wrong:{},'白色花瓣':{},'黃色花瓣':{}},'slots':[slot],'selected':wrong}
        self.assertFalse(_apply_label_refinement(catalog,slot,label('紅色鸚鵡鬱金香',2,.7)))
        self.assertIsNone(slot['name'])
        self.assertTrue(slot['identity_conflict'])
        self.assertNotIn(wrong,catalog['cards'])
        self.assertNotIn('紅色鸚鵡鬱金香',catalog['cards'])
        self.assertIsNone(catalog['selected'])

    def test_catalog_badge_right_alignment_not_nectar_or_adjacent_cell(self):
        def digit(value,x,y):
            return dict(text=str(value),confidence=1,x=x-.01,y=y-.005,width=.02,height=.01)
        count=_slot_count([digit(34,.600,.643),digit(272,.41,.54),digit(39,.29,.643)],.7,1)
        self.assertEqual(count['count'],34)
        count=_slot_count([digit(0,.901,.643)],.7,2)
        self.assertEqual(count['count'],0)

    def test_full_frame_plus_local_roi_confirms_count(self):
        c=dict(count=73,confidence=1,count_confirmed=False,count_status='observed')
        s={};_merge_count(c,s,73,1)
        self.assertTrue(c['count_confirmed']);self.assertEqual(s['count'],73)

    def test_zero_is_a_value_but_conflicts_stay_unknown(self):
        c=dict(count=0,confidence=1,count_confirmed=False,count_status='observed')
        _merge_count(c,{},0,1);self.assertEqual(c['count'],0);self.assertTrue(c['count_confirmed'])
        c=dict(count=12,confidence=1,count_status='observed')
        _merge_count(c,{},2,1);self.assertIsNone(c['count'])
        _merge_count(c,{},2,1);self.assertIsNone(c['count'])

    def test_unknown_planting_can_read_inventory_without_granting_running(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'frame.png'
            Image.new('RGB',(1179,2556),(230,248,248)).save(path)
            menu={'valid':True,'sheet_y':.235,'planting':None,'cards':{}}
            ocr={'width':1179,'height':2556,
                 'lines':[label('白色花瓣',0,.70),label('黃色花瓣',1,.70)]}
            result=parse_catalog(ocr,path,menu)
            self.assertIn('黃色花瓣',result['cards'])
            self.assertIsNone(menu['planting'])
            self.assertIsNone(result['cards']['黃色花瓣']['count'])
            menu['valid']=False
            self.assertFalse(parse_catalog(ocr,path,menu)['valid'])
    def test_roi_without_independent_agreement_is_not_confirmed(self):
        c=dict(count=None,confidence=0,count_status='unread')
        _merge_count(c,{},8,1);self.assertFalse(c['count_confirmed'])
        _merge_count(c,{},8,1);self.assertTrue(c['count_confirmed'])

    def parse(self,lines,*,banner=False):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'frame.png'
            img=Image.new('RGB',(1179,2556),(230,248,248));d=ImageDraw.Draw(img)
            d.ellipse((40,2300,183,2460),fill='white')
            if banner:d.rectangle((32,920,1150,1250),fill=(70,205,190))
            img.save(path)
            return parse_catalog({'width':1179,'height':2556,'lines':lines},path,
                                 {'sheet_y':.235,'planting':True,'cards':{}})

    def test_back_button_does_not_disable_other_columns(self):
        result=self.parse([label('白色花瓣',0,.70),label('黃色花瓣',1,.70),
                           label('藍色花瓣',0,.94),label('白色洋桔梗',1,.94)])
        self.assertTrue(result['cards']['黃色花瓣']['action_safe'])
        self.assertFalse(result['cards']['藍色花瓣']['action_safe'])
        self.assertEqual(result['cards']['藍色花瓣']['slot_state'],'obscured')

    def test_above_old_cutoff_source_label_remains_inventory_evidence(self):
        result=self.parse([label('白色花瓣',0,.465),label('黃色花瓣',1,.465),
                           label('藍色花瓣',0,.702),label('白色洋桔梗',1,.702)])
        self.assertIn('白色花瓣',result['cards'])
        self.assertFalse(result['cards']['白色花瓣']['action_safe'])

    def test_banner_text_never_creates_phantom_flower_row(self):
        lines=[label('白色花瓣',0,.70),label('黃色花瓣',1,.70),
               label('秋季節慶活動進行中',1,.46)]
        result=self.parse(lines,banner=True)
        self.assertTrue(result['banner']['present'])
        self.assertTrue(all(slot['row_y']>.515 for slot in result['slots']))

    def test_entire_missing_edge_row_is_reserved_without_ocr(self):
        rows=_visible_grid_rows([.627,.864],{'present':False})
        self.assertEqual(len(rows),3)
        self.assertAlmostEqual(rows[0],.390)
        rows=_visible_grid_rows([.627],{'present':False})
        self.assertEqual(len(rows),3)
        self.assertAlmostEqual(rows[-1],.864)

    def test_empty_requires_visible_blank_pixels_not_missing_ocr(self):
        image=Image.new('RGB',(1179,2556),(230,248,248))
        slot=_build_slot(.70,2,[],{},image,False)
        self.assertEqual(slot['state'],'empty')
        # An unread bottle/badge is not empty, even when OCR returned nothing.
        ImageDraw.Draw(image).rectangle((900,1400,975,1660),fill='white')
        self.assertEqual(_build_slot(.70,2,[],{},image,False)['state'],'unread')
        image=Image.new('RGB',(1179,2556),(230,248,248))
        self.assertNotEqual(_build_slot(.94,0,[],{},image,True)['state'],'empty')

    def test_plain_white_empty_stays_pending_without_frame_gates(self):
        image=Image.new('RGB',(1179,2556),'white')
        slot=_build_slot(.866,2,[],{},image,False)
        self.assertEqual(slot['state'],'unread')
        self.assertEqual(slot.get('empty_candidate'),'visible_blank_white')

    @unittest.skipUnless((ACCEPTANCE_DIR/'run17-mid.png').is_file(),
                         'run17 acceptance image is not present')
    def test_run17_bottom_label_is_inventory_read_and_white_slot_promotes(self):
        def label(name,col,y):
            return dict(text=name,confidence=1,
                        x=(.2,.5,.8)[col]-.08,y=y-.01,width=.16,height=.02)
        lines=[label('黃色金魚草',0,.866),label('藍色金魚草',1,.866)]
        menu={'sheet_y':.235,'planting':True,'cards':{},
              'header_remaining':100,'header_roi_remaining':100,
              'header_roi_confidence':1}
        result=parse_catalog({'width':1179,'height':2556,'lines':lines},
                             ACCEPTANCE_DIR/'run17-mid.png',menu)
        yellow=result['cards']['黃色金魚草']
        self.assertEqual(yellow['slot_state'],'read')
        # Inventory is recovered, but the historical broad return-overlay
        # gate still keeps the left-column tap unsafe.
        self.assertFalse(yellow['action_safe'])
        empty=[slot for slot in result['slots']
               if slot['column']==2 and abs(slot['row_y']-.866)<.02]
        self.assertEqual(len(empty),1)
        self.assertEqual(empty[0]['state'],'empty')
        self.assertEqual(empty[0]['empty_evidence'],'visible_blank_white')
        self.assertTrue(result['scrollbar']['valid'])
        self.assertTrue(result['scroll_safe'])

    def test_black_or_unknown_frame_never_becomes_white_empty(self):
        for color in ((0,0,0),(90,120,150)):
            image=Image.new('RGB',(1179,2556),color)
            slot=_build_slot(.70,2,[],{},image,False)
            self.assertEqual(slot['state'],'unread')
            self.assertNotIn('empty_candidate',slot)

    def test_safe_gutter_rejects_white_and_caps_before_back_overlay(self):
        image=Image.new('RGB',(1179,2556),(255,255,255))
        self.assertIsNone(_safe_gutter(image))
        draw=ImageDraw.Draw(image)
        draw.rectangle((round(.028*1178),round(.36*2555),
                        round(.044*1178),round(.53*2555)),fill=(234,249,247))
        region, sample_count, ratio=_safe_gutter(image)
        self.assertGreaterEqual(sample_count, 10)
        self.assertGreaterEqual(ratio, .8)
        self.assertGreaterEqual(region[3]-region[1], .12)
        self.assertLess(region[3], .84)

    def test_scrollbar_fixture_recognizes_top_and_middle_positions(self):
        def fixture(thumb_top, thumb_bottom):
            image=Image.new('RGB',(1179,2556),(255,255,255))
            draw=ImageDraw.Draw(image)
            draw.rectangle((round(.980*1179),round(.373*2556),
                            round(.986*1179),round(.947*2556)),fill=(223,225,249))
            draw.rectangle((round(.980*1179),round(thumb_top*2556),
                            round(.986*1179),round(thumb_bottom*2556)),fill=(190,195,241))
            return image

        top=_scrollbar_evidence(fixture(.380,.429))
        self.assertTrue(top['valid'])
        self.assertTrue(top['at_top'])
        self.assertFalse(top['at_bottom'])
        middle=_scrollbar_evidence(fixture(.444,.493))
        self.assertTrue(middle['valid'])
        self.assertFalse(middle['at_top'])
        self.assertFalse(middle['at_bottom'])

    def test_white_catalog_gutter_requires_labels_header_and_scrollbar(self):
        def parse(*, names=True, header=True, bar=True, obstacle=False):
            with tempfile.TemporaryDirectory() as folder:
                path=Path(folder)/'white-grid.png'
                image=Image.new('RGB',(1179,2556),'white'); draw=ImageDraw.Draw(image)
                if header:
                    draw.rectangle((530,520,590,568),fill=(100,70,40))
                if bar:
                    draw.rectangle((1155,954,1163,2420),fill=(223,225,249))
                    draw.rectangle((1155,1140,1163,1270),fill=(190,195,241))
                if obstacle:
                    draw.rectangle((20,920,70,2140),fill=(245,100,70))
                image.save(path)
                lines=[label('白色風鈴草',0,.70),label('紅色風鈴草',1,.70)] if names else []
                return parse_catalog(dict(width=1179,height=2556,lines=lines),path,
                                     dict(sheet_y=.235,planting=False,cards={}))
        good=parse()
        self.assertTrue(good['scroll_safe'])
        self.assertLess(good['scroll_region'][3],.84)
        self.assertGreater(good['scroll_region'][1],.37)
        self.assertLessEqual(good['scroll_region'][2],.055)
        self.assertFalse(parse(names=False)['scroll_safe'])
        self.assertFalse(parse(header=False)['scroll_safe'])
        self.assertFalse(parse(bar=False)['scroll_safe'])
        self.assertFalse(parse(obstacle=True)['scroll_safe'])

    @unittest.skipUnless((ACCEPTANCE_DIR/'run10-scroll-unsafe.png').is_file(),
                         'run10 acceptance image is not present')
    def test_run10_scroll_image_has_pale_gutter_and_valid_middle_scrollbar(self):
        with Image.open(ACCEPTANCE_DIR/'run10-scroll-unsafe.png') as image:
            image=image.convert('RGB')
            region, _, _=_safe_gutter(image)
            self.assertIsNotNone(region)
            self.assertGreaterEqual(region[3]-region[1], .12)
            self.assertLess(region[3], .84)
            bar=_scrollbar_evidence(image)
            self.assertTrue(bar['valid'])
            self.assertFalse(bar['at_top'])
            self.assertFalse(bar['at_bottom'])

    @unittest.skipUnless((ACCEPTANCE_DIR/'run10-before.png').is_file(),
                         'run10 before image is not present')
    def test_run10_before_image_recognizes_top_scrollbar(self):
        with Image.open(ACCEPTANCE_DIR/'run10-before.png') as image:
            bar=_scrollbar_evidence(image.convert('RGB'))
            self.assertTrue(bar['valid'])
            self.assertTrue(bar['at_top'])
            self.assertFalse(bar['at_bottom'])

    def test_single_frame_blank_does_not_complete_coverage(self):
        from core.petal_catalog_runtime import _coverage_frame
        second={'catalog':{'slots':[{'column':2,'row_y':.7,'state':'empty'}]}}
        result=_coverage_frame({'catalog':{'slots':[]}},second)
        self.assertEqual(result['catalog']['slots'][0]['state'],'unread')
        self.assertEqual(_coverage_frame(second,second)['catalog']['slots'][0]['state'],'empty')

if __name__=='__main__':unittest.main()
