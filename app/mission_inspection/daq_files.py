"""Follow exact DAQ file channels learned from verified retained JPEG/PNG captures."""
import json

from .util import encode, sha


def _instrument(ident):
    """Only instrument-camera images are queued (gauge_reader.hints.INSTRUMENT_CHANNELS)."""
    try:
        from gauge_reader.hints import is_inspection
    except ImportError:
        return True
    return is_inspection(ident.action_id.action_name, ident.channel)


def _prefix(serial, epoch):
    return 'daq_file_channel:' + sha(encode([serial, epoch]).encode()) + ':'


def remember_channel(store, serial, epoch, channel, after_id):
    if not channel or channel.startswith('project-gauge-ai/'):
        raise ValueError('Cannot enroll an empty or derived DAQ file channel')
    if not isinstance(after_id, int) or after_id < 0:
        raise ValueError('Invalid capture ID at enrollment')
    key = _prefix(serial, epoch) + sha(channel.encode())
    value = encode({'channel': channel, 'after_id': after_id})
    with store.connection() as db:
        # Re-imports must never move an existing enrollment forward and skip captures.
        db.execute('INSERT OR IGNORE INTO kv(key,value) VALUES (?,?)', (key, value))


def observed_channels(store, serial, epoch):
    prefix = _prefix(serial, epoch)
    with store.connection() as db:
        rows = db.execute('SELECT value FROM kv WHERE key>=? AND key<? ORDER BY key',
                          (prefix, prefix + 'g')).fetchall()  # suffix is a lowercase hex digest
    return [json.loads(row[0]) for row in rows]


class FilePoller:
    def __init__(self, store, serial, epoch, native):
        self.store, self.serial, self.epoch, self.native = store, serial, epoch, native
        self.rotation = 0

    def once(self, converter):
        # history uses collector.connect, so load the shared transport and decoder only at use.
        channels = observed_channels(self.store, self.serial, self.epoch)
        if not channels:
            return 0, []
        from .daq_history import BoundedDAQ, payload
        from .collector import scalar_max
        maximum = scalar_max(self.native.client.query_max_capture_id(timeout=15))
        if maximum and self.native.semantics is None:
            self.native.detect_semantics(maximum)
        transport = BoundedDAQ(self.native.client)
        # One body per channel per sweep; resume from the next channel when a busy sweep
        # reaches four bodies. 4 * 48 MiB stays below the shared 256 MiB transport budget.
        n, inspected = 0, 0
        for _ in range(min(32, len(channels))):
            channel = channels[self.rotation % len(channels)]
            self.rotation += 1
            added, count = self._channel(channel, maximum, transport.page, payload, converter)
            n += added
            inspected += count
            if inspected >= 4:
                break
        return n, [entry['channel'] for entry in channels]

    def _channel(self, entry, maximum, page, payload, converter):
        channel = entry['channel']
        native = self.native
        cursor_key = 'daq_file_cursor:' + native.namespace + ':' + sha(channel.encode())
        cursor = int(self.store.get(cursor_key, entry['after_id']))
        if maximum < cursor:
            raise RuntimeError('DAQ file IDs moved backwards. Review robot identity and store epoch.')
        if maximum == cursor:
            return 0, 0
        inclusive = native.semantics == 'inclusive'
        query = native.query(captures_from_id=cursor + int(inclusive), only_include_identifiers=True,
                             include_data=True, include_large=True, order_descending=False)
        query.channels.append(channel)
        rows = page(query).results
        previous = cursor
        for row in rows:
            ident = row.data_id
            if (int(ident.id) <= previous or ident.channel != channel
                    or (native.group and ident.action_id.group_name != native.group)):
                raise RuntimeError('DAQ file identifier query returned an unexpected ID, order, or channel')
            previous = int(ident.id)
        if not rows:
            return 0, 0
        ident = rows[0].data_id
        i = int(ident.id)
        if i > maximum:
            return 0, 0  # A subsequent poll will include captures that arrived after this snapshot.
        target = native.factory(captures_from_id=i if inclusive else i - 1, include_data=True,
                                include_large=True, order_descending=False)
        target.channels.append(channel)
        target.action_ids.add().CopyFrom(ident.action_id)
        matches = [r for r in page(target).results if int(r.data_id.id) == i]
        if not matches or any(r.data_id != ident for r in matches):
            raise RuntimeError('DAQ file #%d changed or expired before download; cursor unchanged.' % i)
        data, meta = payload(matches, converter)
        source_key = native.namespace + ':' + str(i)
        if data is None:
            from google.protobuf.json_format import MessageToDict
            native.store.record(source_key, 'non_image_daq_file', {
                'data_id': MessageToDict(ident, preserving_proto_field_name=True), 'reason': meta})
            new = False
        elif not _instrument(ident):
            native.store.record(source_key, 'skipped_not_instrument_camera', {'channel': ident.channel,
                                                                              'action_name': ident.action_id.action_name})
            new = False
        else:
            _, new = native.store.enqueue(source_key, data, meta, mode='live')
        # Either a durable image or an explicit non-image disposition exists before checkpointing.
        self.store.set(cursor_key, i)
        return int(new), 1


class FileDiscoveryPoller:
    """Follow new data/large-data captures without a hard-coded instrument list.

    Discovery is identifier-only. Each body is downloaded with exact action and
    channel filters and compared with its entire discovered DataIdentifier before
    decoding. A file is an image only after checking its bytes, not its channel
    name. Native-image and file cursors remain independent, so one cannot skip
    records merely because the other advanced. The caller explicitly enables
    this path and supplies the collector's initial durable watermark.
    """
    def __init__(self, store, serial, epoch, native, after_id):
        self.store, self.native = store, native
        self.key = 'daq_file_discovery_cursor:' + native.namespace
        self.channels_key = 'daq_file_discovery_channels:' + native.namespace
        if store.get(self.key) is None:
            store.set(self.key, int(after_id))

    def once(self, converter):
        from .daq_history import BoundedDAQ, payload
        from .collector import scalar_max
        from google.protobuf.json_format import MessageToDict

        native = self.native
        cursor = int(self.store.get(self.key))
        maximum = scalar_max(native.client.query_max_capture_id(timeout=15))
        channels = self.store.get(self.channels_key, [])
        if maximum < cursor:
            raise RuntimeError('DAQ file discovery IDs moved backwards; review store epoch')
        if maximum == cursor:
            return 0, channels
        if native.semantics is None:
            native.detect_semantics(maximum)
        inclusive = native.semantics == 'inclusive'
        query = native.query(captures_from_id=cursor + int(inclusive), only_include_identifiers=True,
                             include_data=True, include_large=True, order_descending=False)
        transport = BoundedDAQ(native.client)
        identifiers = transport.page(query).results
        previous = cursor
        # Validate the whole page before saving anything from an invalid order
        # or wrong mission filter. No channel enrollment is assumed sufficient.
        for row in identifiers:
            ident = row.data_id
            if (int(ident.id) <= previous or not ident.channel or
                    (native.group and ident.action_id.group_name != native.group)):
                raise RuntimeError('DAQ discovery returned an unexpected ID, order, channel, or group')
            previous = int(ident.id)
        saved, inspected = 0, 0
        for row in identifiers:
            ident = row.data_id
            capture_id = int(ident.id)
            if capture_id > maximum or inspected >= 4:
                break
            source_key = native.namespace + ':' + str(capture_id)
            full_id = MessageToDict(ident, preserving_proto_field_name=True)
            if ident.channel.startswith('project-gauge-ai/'):
                self.store.record(source_key, 'derived_output_ignored', {'data_id': full_id})
            elif not _instrument(ident):
                # acoustic, thermal and other extensions' files: not downloaded, never read
                self.store.record(source_key, 'skipped_not_instrument_camera', {'data_id': full_id})
            else:
                target = native.factory(captures_from_id=capture_id if inclusive else capture_id - 1,
                                        include_data=True, include_large=True, order_descending=False)
                target.channels.append(ident.channel)
                target.action_ids.add().CopyFrom(ident.action_id)
                matches = [r for r in transport.page(target).results if int(r.data_id.id) == capture_id]
                if not matches or any(r.data_id != ident for r in matches):
                    raise RuntimeError('Discovered DAQ file changed or expired before download; cursor unchanged')
                data, metadata = payload(matches, converter)
                if data is None:
                    self.store.record(source_key, 'non_image_daq_file', {'data_id': full_id, 'reason': metadata})
                else:
                    _, new = self.store.enqueue(source_key, data, metadata, mode='live')
                    saved += int(new)
                    # Informative only: future identity discovery remains global
                    # and exact; this list is never used to accept an image.
                    if ident.channel not in channels:
                        channels.append(ident.channel)
                        self.store.set(self.channels_key, channels)
                inspected += 1
            self.store.set(self.key, capture_id)
        return saved, channels
