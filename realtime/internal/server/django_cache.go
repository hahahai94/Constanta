package server

import "encoding/binary"

// django_redis по умолчанию хранит значения через pickle (protocol 5).
// Лимиты общие с Django, поэтому счётчик в Redis должен быть тем же
// pickled-int, иначе cache.incr()/redis INCRBY не поймут друг друга.
func encodeDjangoPickleInt(value int64) []byte {
	// CPython protocol 5 пишет BININT1 (0..255) без FRAME-опкода, а всё
	// остальное внутри FRAME; повторяем bytes-в-bytes для совместимости.
	if value >= 0 && value <= 0xff {
		return []byte{0x80, 0x05, 0x4b, byte(value), 0x2e}
	}
	var body []byte
	switch {
	case value >= 0 && value <= 0xffff:
		body = []byte{0x4d, 0, 0}
		binary.LittleEndian.PutUint16(body[1:], uint16(value))
	case value >= -0x80000000 && value <= 0x7fffffff:
		body = []byte{0x4a, 0, 0, 0, 0}
		binary.LittleEndian.PutUint32(body[1:], uint32(int32(value)))
	default:
		// LONG1: little-endian two's complement минимальной длины.
		var raw [8]byte
		binary.LittleEndian.PutUint64(raw[:], uint64(value))
		n := 8
		if value >= 0 {
			for n > 1 && raw[n-1] == 0 && raw[n-2]&0x80 == 0 {
				n--
			}
		} else {
			for n > 1 && raw[n-1] == 0xff && raw[n-2]&0x80 != 0 {
				n--
			}
		}
		body = append([]byte{0x8a, byte(n)}, raw[:n]...)
	}
	out := make([]byte, 0, 12+len(body))
	out = append(out, 0x80, 0x05, 0x95)
	var frame [8]byte
	binary.LittleEndian.PutUint64(frame[:], uint64(len(body)+1))
	out = append(out, frame[:]...)
	out = append(out, body...)
	out = append(out, 0x2e)
	return out
}

func decodeDjangoPickleInt(raw []byte) (int64, bool) {
	if len(raw) < 3 || raw[0] != 0x80 {
		return 0, false
	}
	i := 2
	if i < len(raw) && raw[i] == 0x95 {
		if i+9 > len(raw) {
			return 0, false
		}
		i += 9
	}
	if i >= len(raw) {
		return 0, false
	}
	var value int64
	switch raw[i] {
	case 0x4b: // BININT1
		if i+2 > len(raw) {
			return 0, false
		}
		value = int64(raw[i+1])
	case 0x4d: // BININT2
		if i+3 > len(raw) {
			return 0, false
		}
		value = int64(binary.LittleEndian.Uint16(raw[i+1 : i+3]))
	case 0x4a: // BININT
		if i+5 > len(raw) {
			return 0, false
		}
		value = int64(int32(binary.LittleEndian.Uint32(raw[i+1 : i+5])))
	case 0x8a: // LONG1
		if i+2 > len(raw) {
			return 0, false
		}
		n := int(raw[i+1])
		if n < 1 || n > 8 || i+2+n > len(raw) {
			return 0, false
		}
		var buf [8]byte
		copy(buf[:], raw[i+2:i+2+n])
		if raw[i+2+n-1]&0x80 != 0 {
			for j := n; j < 8; j++ {
				buf[j] = 0xff
			}
		}
		value = int64(binary.LittleEndian.Uint64(buf[:]))
	default:
		return 0, false
	}
	return value, true
}
