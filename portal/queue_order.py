"""Shared Firestore queue ordering for the portal and portable agent."""


def ordered_commands(commands, preferred):
    positions = {key: i for i, key in enumerate(preferred)}
    return sorted(
        commands,
        key=lambda cmd: (
            positions.get(cmd["command_id"], len(preferred)),
            cmd.get("created_at_ms") or 0,
        ),
    )


def order_reference(fs, agents_collection, device_id, commands_collection):
    return (
        fs.collection(agents_collection)
        .document(device_id)
        .collection("queue_order")
        .document(commands_collection)
    )


def read_queue(query, order_ref, transaction=None, *, summaries=True):
    order = order_ref.get(transaction=transaction).to_dict() or {}
    if summaries:
        query = query.select(["sequence_name", "created_at_ms", "origin_session_id"])
    # Stable FIFO for legacy commands created within the same millisecond.
    snapshots = sorted(
        query.stream(transaction=transaction), key=lambda snap: (snap.create_time, snap.id)
    )
    commands = [dict(snap.to_dict(), command_id=snap.id) for snap in snapshots]
    return ordered_commands(commands, order.get("command_ids", []))


def next_command_id(query, order_ref, transaction):
    for item in read_queue(query, order_ref, transaction):
        session_id = item.get("origin_session_id")
        if isinstance(session_id, str) and session_id.strip():
            return item["command_id"]
    return None
