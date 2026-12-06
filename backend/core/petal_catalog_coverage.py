"""Logical row/slot evidence across overlapping views; never an action map.

Only literal identities link views. Gesture distance is not a scroll offset.
Unlinked views cannot prove coverage, even after reaching a physical boundary.
"""
from .petal_catalog import flower_name, number


class CatalogCoverage:
    def __init__(self):
        self.rows = {}
        self.positions = {}
        self.views = []
        self.gaps = 0
        self.top = False
        self.bottom = False
        self.has_slot_evidence = False

    def observe(self, frame, page):
        catalog = frame.get('catalog', {})
        slots = catalog.get('slots')
        if not isinstance(slots, list) or not slots:
            # Old/replayed schemas may yield inventory, never full coverage.
            return False
        grouped = []
        for slot in sorted((s for s in slots if isinstance(s,dict) and number(s.get('row_y'))),
                           key=lambda s: s['row_y']):
            if not isinstance(slot, dict) or not number(slot.get('row_y')):
                continue
            y = slot['row_y']
            col = slot.get('column')
            if type(col) is not int or not 0 <= col <= 2 or not 0 <= y <= 1:
                continue
            row = next((r for r in grouped if abs(r[0]-y) < .025), None)
            if row is None:
                row = [y, {}]
                grouped.append(row)
            row[1][col] = slot
        if not grouped:
            return False
        # Missing an entire OCR row must not compress physical rows into a
        # contiguous logical index. Reserve the omitted slots for later views.
        expanded=[]
        for row in grouped:
            if expanded:
                gap=row[0]-expanded[-1][0]
                while gap > .237*1.6:
                    expanded.append([expanded[-1][0]+.237,{}])
                    gap=row[0]-expanded[-1][0]
            expanded.append(row)
        grouped=expanded
        offsets = set()
        for index, (_, columns) in enumerate(grouped):
            for slot in columns.values():
                name = flower_name(slot.get('name'))
                if name in self.positions:
                    offsets.add(self.positions[name][0]-index)
        if len(offsets) > 1:
            self.gaps += 1  # ordering changed or OCR contradicted prior view
            return False
        if offsets:
            offset = offsets.pop()
        elif not self.rows:
            offset = 0
        else:
            self.gaps += 1
            return False
        self.has_slot_evidence = True
        anchors = []
        for index, (y, columns) in enumerate(grouped):
            rank = offset+index
            saved = self.rows.setdefault(rank, {})
            for col in range(3):
                slot = columns.get(col, {'state':'unread', 'name':None})
                name = flower_name(slot.get('name'))
                state = slot.get('state', 'unread')
                if name is not None:
                    prior = saved.get(col, {})
                    if prior.get('name') not in (None, name):
                        self.gaps += 1
                        continue
                    self.positions[name] = (rank,col)
                    anchors.append(name)
                # A later obscured view must not erase proven identity/empty.
                if saved.get(col, {}).get('state') in ('read','empty') and state not in ('read','empty'):
                    continue
                saved[col] = dict(name=name, state=state, page=page, row_y=y)
        self.views.append(dict(page=page, anchors=anchors, offset=offset))
        return True

    def summary(self):
        unresolved = []
        seen = confirmed = empty = 0
        for row, columns in sorted(self.rows.items()):
            for col, slot in sorted(columns.items()):
                state = slot['state']
                if state == 'empty':
                    empty += 1
                    continue
                seen += 1
                if state == 'read' and slot.get('name'):
                    confirmed += 1
                else:
                    unresolved.append(dict(row=row, column=col, state=state,
                                           page=slot.get('page'), name=slot.get('name')))
        return dict(top_confirmed=self.top, bottom_confirmed=self.bottom,
                    slot_evidence=self.has_slot_evidence, seen_slots=seen,
                    recognized_slots=confirmed, empty_slots=empty,
                    unresolved_slots=unresolved, continuity_gaps=self.gaps,
                    complete=(self.top and self.bottom and self.has_slot_evidence
                              and not unresolved and self.gaps == 0))

    def direction_hint(self, target, visible_names):
        position = self.positions.get(target)
        current = [self.positions[n][0] for n in visible_names if n in self.positions]
        if position is None or not current:
            return None
        return 'up' if position[0] < min(current) else 'down' if position[0] > max(current) else None
