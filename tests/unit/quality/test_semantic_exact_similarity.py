"""Exact stdlib parity and separation of similarity from field relation."""
import itertools
import json
import random
from difflib import SequenceMatcher

from omnicrawler.quality import semantic_changes as m


def oracle(before,after):
    args=[json.dumps(m.normalize_value(v),ensure_ascii=False,sort_keys=True,default=str)
          for v in (before or {},after or {})]
    return round(SequenceMatcher(None,*args).ratio(),4)

def test_random_and_explicit_quote_order_types():
    single=[None,True,False,0,-0.0,1,1.0,2,"1"," 1 ","", "日本語  café", "\t日本語 café ",
            ["same","same","other"],["other","same","same"],{"a":[True,None]}, {"a":[1,None]},
            "a"*5000+"end","a"*5000+"different"]
    forms=[{"v":x} for x in single]
    pairs=list(itertools.product(forms,repeat=2))
    rng=random.Random(20261215)
    for i in range(100):
        data=[rng.choice(single[:-2]) for _ in range(10)]
        before={"x":data,"y": {"inner":i}, "fetched_at": "changed"}
        after={"y": {"inner":i}, "x":list(data), "fetched_at": "changed"}
        pairs.extend([(before,after),(before,after|{"fetched_at":"different"}),(before,after|{"x":data[::-1]})])
    pairs.extend([({},{}),({"a":None},{}),({"tag":"a"*300},{"tag":"a"*300})])
    for before,after in pairs:
        for ignored in (set(),{"fetched_at","v"}):
            observed=m.compare_record_data(before,after,ignored_fields=ignored)
            assert observed.similarity==oracle(before,after)
            assert observed.before is before or not before
            assert observed.after is after or not after
            assert observed.change_type==("unchanged" if m.same_record_data(before,after,ignored_fields=ignored) else "modified")

def test_only_exact_normalized_text_bypasses_matcher(monkeypatch):
    seen=[]
    real=m.SequenceMatcher
    def counted(*args):
        seen.append(args)
        return real(*args)
    monkeypatch.setattr(m,"SequenceMatcher",counted)
    assert m.compare_record_data({},{}).similarity==1.0
    assert m.compare_record_data({"v":" a\t b "},{"v":"a b"}).similarity==1.0
    assert m.compare_record_data({"v":0},{"v":0.0}).change_type=="unchanged"
    assert m.compare_record_data({"v":True},{"v":1}).change_type=="modified"
    assert m.compare_record_data({"v":1},{"v":"1"}).change_type=="modified"
    skipped_or_not=len(seen)
    assert skipped_or_not==3
    # An ignored value still changes display similarity; don't infer ratio
    # from the unchanged semantic label.
    another=m.compare_record_data({"fetched_at":"before"},{"fetched_at":"after"},ignored_fields={"fetched_at"})
    assert another.change_type=="unchanged" and another.similarity!=1.0
    assert len(seen)==4
    # Empty normalized sequence at the stdlib boundary, where empty maps
    # normally serialize as "{ }" without the space.
    with monkeypatch.context() as patch:
        patch.setattr(m.json, "dumps", lambda *args, **kwargs: "")
        assert m.compare_record_data({"x":True},{"x":False}).change_type=="modified"
        assert m.compare_record_data({"x":True},{"x":False}).similarity==1.0
        assert len(seen)==4
    # The pre-round ratio can be less than one even when rounded display
    # similarity is 1.0, so similar-but-different inputs must still compare.
    f="x"*20000
    almost=m.compare_record_data({"x":f+"a"},{"x":f+"b"})
    assert almost.change_type=="modified" and almost.similarity==1.0 and len(seen)==5
