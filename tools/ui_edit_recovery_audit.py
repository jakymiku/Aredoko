"""UIA-only edit recovery against the generated two-item catalog."""
import sqlite3
import time
from contextlib import closing

from native_ui_tools import inspect_element


def audit(ui, tree, shot, report, check, target):
    db_file = target / 'catalog.sqlite'
    with closing(sqlite3.connect(db_file)) as db:
        first, second = [row[0] for row in db.execute('SELECT id FROM items ORDER BY id LIMIT 2')]
        with db:
            db.execute('UPDATE items SET reviewed=1 WHERE id=?', (first,))

    def row():
        with closing(sqlite3.connect(db_file)) as db:
            tags, reviewed = db.execute('SELECT tags, reviewed FROM items WHERE id=?', (first,)).fetchone()
            shelves = [x[0] for x in db.execute('SELECT s.name FROM item_shelves k JOIN shelves s ON s.id=k.shelf_id WHERE k.item_id=?',(first,))]
            return tags, reviewed, shelves

    def until(label, fn):
        deadline = time.monotonic()+8
        while not fn():
            if time.monotonic()>deadline:
                break
            time.sleep(.06)
        check(label, fn())

    def wait(selector, value=None, property_name=None, contains=False):
        args = ['wait-for', selector, '-t', '10000']
        if value is not None: args += ['--value',value]
        if property_name is not None: args += ['-p',property_name]
        if contains: args += ['--contains']
        ui(*args)

    def select(item):
        ident = 'Item'+str(item)
        wait(ident)
        ui('invoke', ident, '--action', 'select')

    def search(query, count):
        ui('set-value','TxtQuery',query)
        ui('invoke','BtnSearch')
        wait('TxtCount',count)
        wait('ItemList','True','IsEnabled')

    search('', '2 件')
    select(first)
    if 'TxtTags' not in tree():
        ui('invoke','BtnDetails')
    wait('TxtTags','True','IsEnabled')
    ui('set-value','TxtTags','unique-edit-proof')
    ui('invoke','BtnCommitTagInput')
    until('valid tag saved, pre-existing reviewed flag retained', lambda: 'unique-edit-proof' in row()[0] and row()[1] == 1)
    wait('TxtTags','True','IsEnabled')
    ui('invoke','BtnChooseShelves')
    wait('ChooseShelfNewName')
    ui('set-value','ChooseShelfNewName','edit-test-shelf')
    ui('invoke','ChooseShelfCreateNew')
    wait('ChooseShelfSelectionCount','1 件を選択',contains=True)
    ui('invoke','PrimaryButton')
    until('shelf, tag and reviewed flag persisted together', lambda: 'unique-edit-proof' in row()[0] and row()[1:] == (1,['edit-test-shelf']))
    wait('TxtTags','True','IsEnabled')
    ui('set-value','TxtTags','x'*61)
    ui('invoke','BtnCommitTagInput')
    wait('TxtEditStatus','各60文字以内',contains=True)
    wait('RemoveDraftTag1')
    label=lambda: inspect_element(ui,'TxtEditStatus')['name']
    report['first_invalid_save_message']=label()
    check('validation survives the queued input clear', '各60文字以内' in label())
    ui('set-value','TxtTags','pending')
    wait('BtnCommitTagInput','True','IsEnabled')
    check('typing cannot erase a rejected chip error', '各60文字以内' in label())
    ui('set-value','TxtTags','')
    wait('BtnCommitTagInput','False','IsEnabled')
    check('a second text clear still retains validation', '各60文字以内' in label())
    ui('invoke','BtnSave')
    wait('TxtEditStatus','各60文字以内',contains=True)
    report['retry_invalid_save_message']=label()
    check('failed retry keeps validation', '各60文字以内' in label())
    state=tree()
    check('validation failure leaves Save and Revert actions',all(key in state and state[key].get('isEnabled', False) for key in ('BtnSave','BtnRevertEdits')))
    check('validation failure cleared input while leaving draft',not inspect_element(ui,'TxtTags').get('value'))
    select(second)
    wait('CloseButton','編集を続ける')
    ui('invoke','CloseButton')
    ui('wait-for','CloseButton','--gone','-t','10000')
    check('continue retains original item and draft', 'RemoveDraftTag1' in tree() and 'x'*61 not in row()[0])
    select(second)
    wait('PrimaryButton','変更を破棄')
    ui('invoke','PrimaryButton')
    ui('wait-for','PrimaryButton','--gone','-t','10000')
    check('discard keeps committed tag/shelf/reviewed state', 'unique-edit-proof' in row()[0] and row()[1:] == (1,['edit-test-shelf']))

    ui('invoke','NavHistory')
    wait('TxtCount','0 件')
    wait('ItemList','True','IsEnabled')
    wait('BtnSearchCategoryAI','False','IsEnabled')
    wait('BtnSearchCategoryText','False','IsEnabled')
    ui('invoke','BtnNavigationBack')
    wait('TxtCount','2 件')
    wait('ItemList','True','IsEnabled')
    wait('BtnSearchCategoryAI','True','IsEnabled')
    check('history locks search categories and Back restores them',True)

    search('unique-edit-proof','1 件')
    select(first)
    if 'TxtTags' not in tree():
        ui('invoke','BtnDetails')
    wait('RemoveDraftTag0')
    ui('invoke','RemoveDraftTag0')
    wait('TxtCount','0 件')
    wait('EmptyEditQuery')
    wait('EmptyResetConditions')
    state=tree()
    check('last matching tag removed without losing other edits',
          'unique-edit-proof' not in row()[0] and row()[1:]==(1,['edit-test-shelf']))
    check('last match removed shows edit and reset',
          all(not state[k]['isOffscreen'] for k in ('EmptyEditQuery','EmptyResetConditions')))
    shot('after-removing-last-match')
    ui('invoke','EmptyEditQuery')
    check('editing retains original search text',inspect_element(ui,'TxtQuery')['value']=='unique-edit-proof')
    ui('invoke','EmptyResetConditions')
    wait('TxtCount','2 件')
    wait('ItemList','True','IsEnabled')
    check('reset returns to both items',not inspect_element(ui,'TxtQuery').get('value'))
