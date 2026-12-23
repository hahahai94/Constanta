package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"fmt"
	"image/jpeg"
	"io"
	"mime/multipart"
	"os"
	"path"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/google/uuid"
)

const maxImagePixels = 30_000_000

var imageExtensions = map[string]string{
	"JPEG": ".jpg",
	"PNG":  ".png",
	"GIF":  ".gif",
	"WEBP": ".webp",
	"BMP":  ".bmp",
}

var safeDocumentExtensions = map[string]struct{}{
	".pdf": {}, ".doc": {}, ".docx": {}, ".xls": {}, ".xlsx": {},
	".ppt": {}, ".pptx": {}, ".odt": {}, ".ods": {}, ".odp": {},
	".rtf": {}, ".txt": {}, ".csv": {}, ".md": {}, ".json": {},
	".zip": {}, ".rar": {}, ".7z": {}, ".tar": {}, ".gz": {}, ".bz2": {},
	".mp3": {}, ".ogg": {}, ".oga": {}, ".opus": {}, ".wav": {}, ".flac": {},
	".m4a": {}, ".aac": {}, ".mp4": {}, ".mov": {}, ".avi": {}, ".mkv": {},
	".webm": {},
}

type uploadValidationError struct {
	message string
}

func (e *uploadValidationError) Error() string { return e.message }

func uploadErr(message string) error {
	return &uploadValidationError{message: message}
}

type preparedAttachment struct {
	Type         string
	Extension    string
	OriginalName string
	Data         []byte
	Size         int64
}

// prepareAttachment валидирует файл до разбора reply_to_id, чтобы порядок
// ошибок совпадал с Django и не создавать файл для отклонённого запроса.
func (h *restHandler) prepareAttachment(file *multipart.FileHeader) (*preparedAttachment, error) {
	if file == nil {
		return nil, nil
	}
	handle, err := file.Open()
	if err != nil {
		return nil, err
	}
	defer handle.Close()

	limit := h.cfg.MaxUploadBytes
	if limit <= 0 {
		limit = 10 * 1024 * 1024
	}
	data, err := io.ReadAll(io.LimitReader(handle, limit+1))
	if err != nil {
		return nil, err
	}
	if len(data) == 0 {
		return nil, uploadErr("Пустой файл")
	}
	if int64(len(data)) > limit {
		return nil, uploadErr("Файл слишком большой")
	}

	declared := ""
	if file.Header != nil {
		declared = file.Header.Get("Content-Type")
	}
	attType, extension, err := normalizeUpload(file.Filename, data, declared)
	if err != nil {
		return nil, err
	}
	return &preparedAttachment{
		Type:         attType,
		Extension:    extension,
		OriginalName: file.Filename,
		Data:         data,
		Size:         int64(len(data)),
	}, nil
}

func normalizeUpload(filename string, data []byte, declaredType string) (string, string, error) {
	header := data
	if len(header) > 64 {
		header = header[:64]
	}
	attType := detectAttachmentType(header, declaredType)
	switch attType {
	case "image":
		imageFormat, err := validateImageBytes(data, maxImagePixels)
		if err != nil {
			return "", "", err
		}
		extension, ok := imageExtensions[strings.ToUpper(imageFormat)]
		if !ok {
			return "", "", uploadErr("Неподдерживаемый формат изображения")
		}
		return "image", extension, nil
	case "voice":
		extension := audioExtensionFromMagic(header, declaredType)
		if extension == ".bin" {
			return "file", safeDocumentExtension(filename), nil
		}
		return "voice", extension, nil
	default:
		return "file", safeDocumentExtension(filename), nil
	}
}

func detectAttachmentType(header []byte, declaredType string) string {
	if bytes.HasPrefix(header, []byte("RIFF")) {
		container := []byte(nil)
		if len(header) >= 12 {
			container = header[8:12]
		}
		switch string(container) {
		case "WEBP":
			return "image"
		case "WAVE":
			return "voice"
		default:
			return "file"
		}
	}
	if hasAudioOrVideoSignature(header) {
		return "voice"
	}
	for _, magic := range [][]byte{
		{0xFF, 0xD8, 0xFF},
		{0x89, 'P', 'N', 'G', '\r', '\n', 0x1A, '\n'},
		[]byte("GIF87a"),
		[]byte("GIF89a"),
		{'B', 'M'},
	} {
		if bytes.HasPrefix(header, magic) {
			return "image"
		}
	}
	if strings.HasPrefix(strings.ToLower(declaredType), "image/") {
		return "image"
	}
	return "file"
}

type audioMagic struct {
	magic     []byte
	extension string
}

var audioMagics = []audioMagic{
	{[]byte("OggS"), ".ogg"},
	{[]byte("fLaC"), ".flac"},
	{[]byte("ID3"), ".mp3"},
	{[]byte{0xFF, 0xFB}, ".mp3"},
	{[]byte{0xFF, 0xF3}, ".mp3"},
	{[]byte{0xFF, 0xF2}, ".mp3"},
	{[]byte{0xFF, 0xF1}, ".aac"},
	{[]byte{0xFF, 0xF9}, ".aac"},
	{[]byte{0x1A, 0x45, 0xDF, 0xA3}, ".webm"},
}

func hasAudioOrVideoSignature(data []byte) bool {
	if bytes.HasPrefix(data, []byte("RIFF")) && len(data) >= 12 && string(data[8:12]) == "WAVE" {
		return true
	}
	if len(data) >= 8 && string(data[4:8]) == "ftyp" {
		return true
	}
	for _, item := range audioMagics {
		if bytes.HasPrefix(data, item.magic) {
			return true
		}
	}
	return false
}

func audioExtensionFromMagic(data []byte, declaredType string) string {
	if bytes.HasPrefix(data, []byte("RIFF")) && len(data) >= 12 && string(data[8:12]) == "WAVE" {
		return ".wav"
	}
	if len(data) >= 8 && string(data[4:8]) == "ftyp" {
		if strings.HasPrefix(strings.ToLower(declaredType), "video/") {
			return ".mp4"
		}
		return ".m4a"
	}
	for _, item := range audioMagics {
		if bytes.HasPrefix(data, item.magic) {
			if item.extension == ".ogg" && strings.ToLower(declaredType) == "audio/opus" {
				return ".opus"
			}
			return item.extension
		}
	}
	return ".bin"
}

func safeDocumentExtension(filename string) string {
	cleaned := strings.ReplaceAll(filename, "\\", "/")
	base := path.Base(cleaned)
	idx := strings.LastIndex(base, ".")
	if idx <= 0 {
		return ".bin"
	}
	extension := strings.ToLower(base[idx:])
	if _, ok := safeDocumentExtensions[extension]; ok {
		return extension
	}
	return ".bin"
}

func validateImageBytes(data []byte, maxPixels int) (string, error) {
	if len(data) < 2 {
		return "", uploadErr("Файл не является валидным изображением")
	}
	switch {
	case bytes.HasPrefix(data, []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1A, '\n'}):
		return validatePNG(data, maxPixels)
	case bytes.HasPrefix(data, []byte{0xFF, 0xD8}):
		return validateJPEG(data, maxPixels)
	case bytes.HasPrefix(data, []byte("GIF87a")) || bytes.HasPrefix(data, []byte("GIF89a")):
		return validateGIF(data, maxPixels)
	case len(data) >= 12 && bytes.HasPrefix(data, []byte("RIFF")) && string(data[8:12]) == "WEBP":
		return validateWEBP(data, maxPixels)
	case bytes.HasPrefix(data, []byte("BM")):
		return validateBMP(data, maxPixels)
	case bytes.HasPrefix(data, []byte{0x49, 0x49, 0x2A, 0x00}) ||
		bytes.HasPrefix(data, []byte{0x4D, 0x4D, 0x00, 0x2A}):
		return "TIFF", nil
	case bytes.HasPrefix(data, []byte{0x00, 0x00, 0x01, 0x00}):
		return "ICO", nil
	default:
		return "", uploadErr("Файл не является валидным изображением")
	}
}

func checkImagePixels(width, height int, maxPixels int) error {
	if width <= 0 || height <= 0 {
		return uploadErr("Файл не является валидным изображением")
	}
	if int64(width)*int64(height) > int64(maxPixels) {
		return uploadErr("Слишком большое изображение")
	}
	return nil
}

func validatePNG(data []byte, maxPixels int) (string, error) {
	if len(data) < 8+25 {
		return "", uploadErr("Файл не является валидным изображением")
	}
	pos := 8
	seenIHDR := false
	seenIDAT := false
	seenIEND := false
	for pos < len(data) {
		if pos+12 > len(data) {
			return "", uploadErr("Файл не является валидным изображением")
		}
		length := int(binary.BigEndian.Uint32(data[pos : pos+4]))
		chunkType := string(data[pos+4 : pos+8])
		dataStart := pos + 8
		if length < 0 || dataStart > len(data) || length > len(data)-dataStart-4 {
			return "", uploadErr("Файл не является валидным изображением")
		}
		dataEnd := dataStart + length
		expectedCRC := binary.BigEndian.Uint32(data[dataEnd : dataEnd+4])
		if crc32Checksum(data[pos+4:dataEnd]) != expectedCRC {
			return "", uploadErr("Файл не является валидным изображением")
		}
		if !seenIHDR {
			if chunkType != "IHDR" || length != 13 {
				return "", uploadErr("Файл не является валидным изображением")
			}
			width := int(binary.BigEndian.Uint32(data[dataStart : dataStart+4]))
			height := int(binary.BigEndian.Uint32(data[dataStart+4 : dataStart+8]))
			if err := checkImagePixels(width, height, maxPixels); err != nil {
				return "", err
			}
			seenIHDR = true
		}
		if chunkType == "IDAT" {
			seenIDAT = true
		}
		pos = dataEnd + 4
		if chunkType == "IEND" {
			seenIEND = true
			break
		}
	}
	if !seenIHDR || !seenIDAT || !seenIEND {
		return "", uploadErr("Файл не является валидным изображением")
	}
	return "PNG", nil
}

func validateJPEG(data []byte, maxPixels int) (string, error) {
	if len(data) < 4 || !bytes.HasPrefix(data, []byte{0xFF, 0xD8}) {
		return "", uploadErr("Файл не является валидным изображением")
	}
	cfg, err := jpeg.DecodeConfig(bytes.NewReader(data))
	if err != nil {
		return "", uploadErr("Файл не является валидным изображением")
	}
	if err := checkImagePixels(cfg.Width, cfg.Height, maxPixels); err != nil {
		return "", err
	}
	if bytes.LastIndex(data, []byte{0xFF, 0xD9}) < 2 {
		return "", uploadErr("Файл не является валидным изображением")
	}
	return "JPEG", nil
}

func validateGIF(data []byte, maxPixels int) (string, error) {
	if len(data) < 13 {
		return "", uploadErr("Файл не является валидным изображением")
	}
	width := int(binary.LittleEndian.Uint16(data[6:8]))
	height := int(binary.LittleEndian.Uint16(data[8:10]))
	if err := checkImagePixels(width, height, maxPixels); err != nil {
		return "", err
	}
	pos := 13
	if data[10]&0x80 != 0 {
		tableSize := 3 * (1 << ((data[10] & 0x07) + 1))
		pos += tableSize
		if pos > len(data) {
			return "", uploadErr("Файл не является валидным изображением")
		}
	}
	seenImage := false
	for {
		if pos >= len(data) {
			return "", uploadErr("Файл не является валидным изображением")
		}
		block := data[pos]
		pos++
		switch block {
		case 0x21:
			if pos >= len(data) {
				return "", uploadErr("Файл не является валидным изображением")
			}
			pos++
			for {
				if pos >= len(data) {
					return "", uploadErr("Файл не является валидным изображением")
				}
				size := int(data[pos])
				pos++
				if size == 0 {
					break
				}
				if pos+size > len(data) {
					return "", uploadErr("Файл не является валидным изображением")
				}
				pos += size
			}
		case 0x2C:
			if pos+9 > len(data) {
				return "", uploadErr("Файл не является валидным изображением")
			}
			frameWidth := int(binary.LittleEndian.Uint16(data[pos+4 : pos+6]))
			frameHeight := int(binary.LittleEndian.Uint16(data[pos+6 : pos+8]))
			if err := checkImagePixels(frameWidth, frameHeight, maxPixels); err != nil {
				return "", err
			}
			packed := data[pos+8]
			pos += 9
			if packed&0x80 != 0 {
				tableSize := 3 * (1 << ((packed & 0x07) + 1))
				pos += tableSize
				if pos > len(data) {
					return "", uploadErr("Файл не является валидным изображением")
				}
			}
			if pos >= len(data) {
				return "", uploadErr("Файл не является валидным изображением")
			}
			pos++
			for {
				if pos >= len(data) {
					return "", uploadErr("Файл не является валидным изображением")
				}
				size := int(data[pos])
				pos++
				if size == 0 {
					break
				}
				if pos+size > len(data) {
					return "", uploadErr("Файл не является валидным изображением")
				}
				pos += size
			}
			seenImage = true
		case 0x3B:
			if !seenImage {
				return "", uploadErr("Файл не является валидным изображением")
			}
			return "GIF", nil
		default:
			return "", uploadErr("Файл не является валидным изображением")
		}
	}
}

func validateWEBP(data []byte, maxPixels int) (string, error) {
	pos := 12
	seenBitstream := false
	for pos < len(data) {
		if pos+8 > len(data) {
			return "", uploadErr("Файл не является валидным изображением")
		}
		fourcc := string(data[pos : pos+4])
		size := int(binary.LittleEndian.Uint32(data[pos+4 : pos+8]))
		start := pos + 8
		if size < 0 || start > len(data) || size > len(data)-start {
			return "", uploadErr("Файл не является валидным изображением")
		}
		end := start + size
		payload := data[start:end]
		switch fourcc {
		case "VP8 ":
			if len(payload) < 10 || payload[3] != 0x9D || payload[4] != 0x01 || payload[5] != 0x2A {
				return "", uploadErr("Файл не является валидным изображением")
			}
			width := int(binary.LittleEndian.Uint16(payload[6:8]) & 0x3FFF)
			height := int(binary.LittleEndian.Uint16(payload[8:10]) & 0x3FFF)
			if err := checkImagePixels(width, height, maxPixels); err != nil {
				return "", err
			}
			seenBitstream = true
		case "VP8L":
			if len(payload) < 5 || payload[0] != 0x2F {
				return "", uploadErr("Файл не является валидным изображением")
			}
			bits := binary.LittleEndian.Uint32(payload[1:5])
			width := int(bits&0x3FFF) + 1
			height := int((bits>>14)&0x3FFF) + 1
			if err := checkImagePixels(width, height, maxPixels); err != nil {
				return "", err
			}
			seenBitstream = true
		case "VP8X":
			if len(payload) < 10 {
				return "", uploadErr("Файл не является валидным изображением")
			}
			width := int(uint32(payload[4])|uint32(payload[5])<<8|uint32(payload[6])<<16) + 1
			height := int(uint32(payload[7])|uint32(payload[8])<<8|uint32(payload[9])<<16) + 1
			if err := checkImagePixels(width, height, maxPixels); err != nil {
				return "", err
			}
		}
		pos = end
		if size%2 == 1 {
			pos++
		}
		if pos > len(data) {
			return "", uploadErr("Файл не является валидным изображением")
		}
	}
	if !seenBitstream {
		return "", uploadErr("Файл не является валидным изображением")
	}
	return "WEBP", nil
}

func validateBMP(data []byte, maxPixels int) (string, error) {
	if len(data) < 26 {
		return "", uploadErr("Файл не является валидным изображением")
	}
	pixelOffset := int64(binary.LittleEndian.Uint32(data[10:14]))
	dibSize := int(binary.LittleEndian.Uint32(data[14:18]))
	var width, height int64
	var bpp int
	switch {
	case dibSize == 12:
		if len(data) < 26 {
			return "", uploadErr("Файл не является валидным изображением")
		}
		width = int64(binary.LittleEndian.Uint16(data[18:20]))
		height = int64(binary.LittleEndian.Uint16(data[20:22]))
		bpp = int(binary.LittleEndian.Uint16(data[24:26]))
	case dibSize >= 40:
		if len(data) < 54 {
			return "", uploadErr("Файл не является валидным изображением")
		}
		width = int64(int32(binary.LittleEndian.Uint32(data[18:22])))
		height = int64(int32(binary.LittleEndian.Uint32(data[22:26])))
		bpp = int(binary.LittleEndian.Uint16(data[28:30]))
	default:
		return "", uploadErr("Файл не является валидным изображением")
	}
	if width <= 0 || height == 0 || height == -1<<31 {
		return "", uploadErr("Файл не является валидным изображением")
	}
	if height < 0 {
		height = -height
	}
	if width > int64(maxImagePixels) || height > int64(maxImagePixels) ||
		width*height > int64(maxPixels) {
		return "", uploadErr("Слишком большое изображение")
	}
	switch bpp {
	case 1, 4, 8, 16, 24, 32:
	default:
		return "", uploadErr("Файл не является валидным изображением")
	}
	if pixelOffset < 14 || pixelOffset > int64(len(data)) {
		return "", uploadErr("Файл не является валидным изображением")
	}
	return "BMP", nil
}

func crc32Checksum(data []byte) uint32 {
	var crc uint32 = 0xFFFFFFFF
	for _, b := range data {
		crc ^= uint32(b)
		for i := 0; i < 8; i++ {
			if crc&1 != 0 {
				crc = (crc >> 1) ^ 0xEDB88320
			} else {
				crc >>= 1
			}
		}
	}
	return ^crc
}

func (h *restHandler) storeAttachment(data []byte, extension string, userID int64) (string, string, error) {
	hasher := sha256.New()
	_, _ = hasher.Write(data)
	_, _ = hasher.Write([]byte(strconv.FormatInt(userID, 10)))
	digest := hex.EncodeToString(hasher.Sum(nil))
	relPath := fmt.Sprintf("attachments/%s/%s%s", digest[:2], digest, extension)

	root := h.cfg.MediaRoot
	if root == "" {
		root = resolveMediaRoot()
	}
	fullPath := filepath.Join(root, filepath.FromSlash(relPath))
	if info, err := os.Stat(fullPath); err == nil && info.Mode().IsRegular() && info.Size() > 0 {
		return digest, relPath, nil
	}
	if err := os.MkdirAll(filepath.Dir(fullPath), 0o755); err != nil {
		return "", "", err
	}
	tempPath := fullPath + "." + uuid.NewString() + ".part"
	out, err := os.OpenFile(tempPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
	if err != nil {
		return "", "", err
	}
	cleanup := func() {
		_ = out.Close()
		_ = os.Remove(tempPath)
	}
	if _, err := out.Write(data); err != nil {
		cleanup()
		return "", "", err
	}
	if err := out.Sync(); err != nil {
		cleanup()
		return "", "", err
	}
	if err := out.Close(); err != nil {
		_ = os.Remove(tempPath)
		return "", "", err
	}
	if err := os.Rename(tempPath, fullPath); err != nil {
		if info, statErr := os.Stat(fullPath); statErr == nil && info.Mode().IsRegular() && info.Size() > 0 {
			_ = os.Remove(tempPath)
			return digest, relPath, nil
		}
		_ = os.Remove(tempPath)
		return "", "", err
	}
	return digest, relPath, nil
}
