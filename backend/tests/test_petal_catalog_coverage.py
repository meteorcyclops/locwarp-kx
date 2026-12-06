import sys
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).parents[1]))
from core.petal_catalog_coverage import CatalogCoverage

WHITE,YELLOW,RED,BLUE = ('白色花瓣','黃色花瓣','紅色花瓣','藍色花瓣')

def view(rows):
    slots=[]
    for i,row in enumerate(rows):
        for col,item in enumerate(row):
            name,state=item if isinstance(item,tuple) else (item,'read' if item else 'empty')
            slots.append(dict(row_y=.55+.237*i,column=col,name=name,state=state))
    return {'catalog':{'slots':slots}}

class CoverageTests(unittest.TestCase):
    def test_entire_missing_middle_row_cannot_be_compressed_away(self):
        f=view([[WHITE,YELLOW,RED],[BLUE,'白色洋桔梗','黃色洋桔梗']])
        for s in f['catalog']['slots']:
            s['row_y']=.39 if s['row_y']<.6 else .864
        c=CatalogCoverage();c.top=c.bottom=True
        c.observe(f,0)
        self.assertFalse(c.summary()['complete'])
        self.assertEqual(len(c.summary()['unresolved_slots']),3)

    def test_overlap_maps_obscured_slot_without_stale_coordinates(self):
        c=CatalogCoverage();c.top=True
        c.observe(view([[WHITE,YELLOW,RED],[(None,'obscured'),'白色洋桔梗','黃色洋桔梗']]),0)
        self.assertEqual(len(c.summary()['unresolved_slots']),1)
        c.observe(view([[BLUE,'白色洋桔梗','黃色洋桔梗'],['紅色洋桔梗','藍色洋桔梗',None]]),1)
        c.bottom=True
        self.assertTrue(c.summary()['complete'])
        self.assertEqual(c.positions[BLUE],(1,0))
        self.assertEqual(c.summary()['recognized_slots'],8)
        self.assertEqual(c.direction_hint(WHITE,[BLUE]),'up')

    def test_later_obscured_view_does_not_erase_confirmed_slot(self):
        c=CatalogCoverage()
        c.observe(view([[WHITE,YELLOW,RED]]),0)
        c.observe(view([[(None,'obscured'),YELLOW,RED]]),1)
        self.assertEqual(c.summary()['unresolved_slots'],[])
        self.assertEqual(c.positions[WHITE],(0,0))

    def test_no_overlap_never_invents_row_offset(self):
        c=CatalogCoverage();c.top=c.bottom=True
        c.observe(view([[WHITE,YELLOW,RED]]),0)
        self.assertFalse(c.observe(view([[BLUE,'白色洋桔梗','黃色洋桔梗']]),1))
        self.assertFalse(c.summary()['complete'])
        self.assertEqual(c.summary()['continuity_gaps'],1)

    def test_reaching_bottom_alone_never_complete(self):
        c=CatalogCoverage();c.bottom=True
        c.observe(view([[WHITE,YELLOW,RED]]),0)
        self.assertFalse(c.summary()['complete'])

    def test_legacy_names_are_not_full_coverage(self):
        c=CatalogCoverage();c.top=c.bottom=True
        c.observe({'catalog':{'cards':{WHITE:{'count':9}}}},0)
        self.assertFalse(c.summary()['complete'])

    def test_known_name_obscured_still_needs_clear_view(self):
        c=CatalogCoverage();c.top=c.bottom=True
        c.observe(view([[(WHITE,'obscured'),YELLOW,RED]]),0)
        self.assertFalse(c.summary()['complete'])
        c.observe(view([[WHITE,YELLOW,RED]]),1)
        self.assertTrue(c.summary()['complete'])

if __name__=='__main__':unittest.main()
