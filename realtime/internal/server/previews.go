package server

import (
	"errors"
	"fmt"
	"image"
	"image/draw"
	_ "image/gif"
	"image/jpeg"
	_ "image/png"
	"math"
	"os"
	"path/filepath"
	"sync"

	"github.com/google/uuid"
)

const (
	previewMaxEdge   = 480
	previewMaxPixels = 30_000_000
	previewQuality   = 75
)

var previewLocks = struct {
	mu    sync.Mutex
	locks map[string]*sync.Mutex
}{locks: map[string]*sync.Mutex{}}

func previewLock(key string) *sync.Mutex {
	previewLocks.mu.Lock()
	defer previewLocks.mu.Unlock()
	lock := previewLocks.locks[key]
	if lock == nil {
		lock = &sync.Mutex{}
		previewLocks.locks[key] = lock
	}
	return lock
}

// jpegReadable повторяет chat.utils.uploads._jpeg_is_readable: файл
// непустой и декодируется как JPEG.
func jpegReadable(path string) bool {
	info, err := os.Stat(path)
	if err != nil || info.IsDir() || info.Size() <= 0 {
		return false
	}
	f, err := os.Open(path)
	if err != nil {
		return false
	}
	defer f.Close()
	_, err = jpeg.DecodeConfig(f)
	return err == nil
}

// buildImagePreview делает JPEG с максимальной стороной 480 и качеством 75,
// сохраняя пропорции, и атомарно кладёт его в dest. Исходник читается
// только после проверки лимита пикселей по заголовку.
func buildImagePreview(sourcePath, destPath string) error {
	srcFile, err := os.Open(sourcePath)
	if err != nil {
		return err
	}
	defer srcFile.Close()
	cfg, _, err := image.DecodeConfig(srcFile)
	if err != nil {
		return fmt.Errorf("decode config: %w", err)
	}
	if cfg.Width <= 0 || cfg.Height <= 0 || int64(cfg.Width)*int64(cfg.Height) > previewMaxPixels {
		return errors.New("preview source too large")
	}
	if _, err := srcFile.Seek(0, 0); err != nil {
		return err
	}
	src, _, err := image.Decode(srcFile)
	if err != nil {
		return fmt.Errorf("decode image: %w", err)
	}
	bounds := src.Bounds()
	width, height := bounds.Dx(), bounds.Dy()
	if width <= 0 || height <= 0 {
		return errors.New("empty image")
	}
	scale := math.Min(float64(previewMaxEdge)/float64(width), float64(previewMaxEdge)/float64(height))
	targetW, targetH := width, height
	if scale < 1 {
		targetW = int(math.Floor(float64(width) * scale))
		targetH = int(math.Floor(float64(height) * scale))
		if targetW < 1 {
			targetW = 1
		}
		if targetH < 1 {
			targetH = 1
		}
	}

	srcRGBA := image.NewRGBA(image.Rect(0, 0, width, height))
	draw.Draw(srcRGBA, srcRGBA.Bounds(), src, bounds.Min, draw.Src)
	dst := image.NewRGBA(image.Rect(0, 0, targetW, targetH))
	if targetW == width && targetH == height {
		copy(dst.Pix, srcRGBA.Pix)
	} else {
		resampleBilinear(dst, srcRGBA)
	}

	if err := os.MkdirAll(filepath.Dir(destPath), 0o755); err != nil {
		return err
	}
	tmpPath := destPath + "." + uuid.NewString() + ".part"
	tmpFile, err := os.OpenFile(tmpPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	encodeErr := jpeg.Encode(tmpFile, dst, &jpeg.Options{Quality: previewQuality})
	closeErr := tmpFile.Close()
	if encodeErr != nil || closeErr != nil {
		_ = os.Remove(tmpPath)
		if encodeErr != nil {
			return encodeErr
		}
		return closeErr
	}
	if err := os.Rename(tmpPath, destPath); err != nil {
		_ = os.Remove(tmpPath)
		return err
	}
	return nil
}

func resampleBilinear(dst, src *image.RGBA) {
	sw, sh := src.Bounds().Dx(), src.Bounds().Dy()
	dw, dh := dst.Bounds().Dx(), dst.Bounds().Dy()
	for y := 0; y < dh; y++ {
		fy := (float64(y)+0.5)*float64(sh)/float64(dh) - 0.5
		y0 := int(math.Floor(fy))
		wy := fy - float64(y0)
		y1 := y0 + 1
		if y0 < 0 {
			y0 = 0
		}
		if y1 >= sh {
			y1 = sh - 1
		}
		if y0 >= sh {
			y0 = sh - 1
		}
		for x := 0; x < dw; x++ {
			fx := (float64(x)+0.5)*float64(sw)/float64(dw) - 0.5
			x0 := int(math.Floor(fx))
			wx := fx - float64(x0)
			x1 := x0 + 1
			if x0 < 0 {
				x0 = 0
			}
			if x1 >= sw {
				x1 = sw - 1
			}
			if x0 >= sw {
				x0 = sw - 1
			}
			offsets := [4]int{
				src.PixOffset(x0, y0),
				src.PixOffset(x1, y0),
				src.PixOffset(x0, y1),
				src.PixOffset(x1, y1),
			}
			weights := [4]float64{
				(1 - wx) * (1 - wy),
				wx * (1 - wy),
				(1 - wx) * wy,
				wx * wy,
			}
			do := dst.PixOffset(x, y)
			for c := 0; c < 4; c++ {
				value := 0.0
				for i, off := range offsets {
					value += weights[i] * float64(src.Pix[off+c])
				}
				if value < 0 {
					value = 0
				} else if value > 255 {
					value = 255
				}
				dst.Pix[do+c] = uint8(math.Round(value))
			}
		}
	}
}

// imagePreviewPath возвращает путь к валидному JPEG-превью, генерируя его
// при отсутствии или повреждении кэша. Ключ санируется как в Django.
func imagePreviewPath(mediaRoot, sourcePath, cacheKey string) (string, error) {
	key := previewKey(cacheKey, "preview")
	destDir := filepath.Join(mediaRoot, "previews")
	dest := filepath.Join(destDir, key+".jpg")
	lock := previewLock(key)
	lock.Lock()
	defer lock.Unlock()
	if info, err := os.Stat(dest); err == nil && !info.IsDir() {
		if jpegReadable(dest) {
			return dest, nil
		}
		_ = os.Remove(dest)
	}
	if err := os.MkdirAll(destDir, 0o755); err != nil {
		return "", err
	}
	if err := buildImagePreview(sourcePath, dest); err != nil {
		_ = os.Remove(dest)
		return "", err
	}
	if !jpegReadable(dest) {
		_ = os.Remove(dest)
		return "", errors.New("preview verification failed")
	}
	return dest, nil
}
