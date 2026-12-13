from cogs.forteresses import merge_notified


def test_loop_and_relaunch_keep_each_others_notified_targets():
    # The loop scanned targets a, b while a "Relaunch" click wrote a, c: neither may forget the other's.
    fresh = {"notified": ["a", "c"]}
    merge_notified(fresh, ["a", "b"])
    assert fresh["notified"] == ["a", "c", "b"]

    session_without_list = {}
    merge_notified(session_without_list, ["x", "x"])
    assert session_without_list["notified"] == ["x"]
