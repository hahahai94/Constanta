package server

import (
	"crypto/hmac"
	"crypto/md5"
	"crypto/sha1"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"hash"
	"strconv"
	"strings"
)

// checkDjangoPassword проверяет пароль по строке из auth_user.password.
// Поддерживаются хэшеры Django: PBKDF2 (SHA-256/SHA-1) и MD5 (тестовый
// settings-хэшер). Неактивные пароли начинаются с "!" и не совпадают никогда.
func checkDjangoPassword(encoded, password string) bool {
	if encoded == "" || strings.HasPrefix(encoded, "!") {
		return false
	}
	parts := strings.Split(encoded, "$")
	switch parts[0] {
	case "pbkdf2_sha256":
		return checkPBKDF2(parts, password, sha256.New, 32)
	case "pbkdf2_sha1":
		return checkPBKDF2(parts, password, sha1.New, 20)
	case "md5":
		if len(parts) != 3 {
			return false
		}
		sum := md5.Sum([]byte(parts[1] + password))
		expected, err := hex.DecodeString(parts[2])
		if err != nil {
			return false
		}
		return subtle.ConstantTimeCompare(sum[:], expected) == 1
	default:
		return false
	}
}

func checkPBKDF2(parts []string, password string, newHash func() hash.Hash, keyLen int) bool {
	if len(parts) != 4 {
		return false
	}
	iterations, err := strconv.Atoi(parts[1])
	if err != nil || iterations <= 0 {
		return false
	}
	expected, err := base64.StdEncoding.DecodeString(parts[3])
	if err != nil || len(expected) == 0 {
		return false
	}
	derived := pbkdf2Key([]byte(password), []byte(parts[2]), iterations, len(expected), newHash)
	return subtle.ConstantTimeCompare(derived, expected) == 1
}

// pbkdf2Key считает PBKDF2-HMAC по RFC 8018 (ключ заданной длины).
func pbkdf2Key(password, salt []byte, iterations, keyLen int, newHash func() hash.Hash) []byte {
	h := newHash()
	hashLen := h.Size()
	blocks := (keyLen + hashLen - 1) / hashLen
	out := make([]byte, 0, blocks*hashLen)
	var blockIndex [4]byte
	for block := 1; block <= blocks; block++ {
		blockIndex[0] = byte(block >> 24)
		blockIndex[1] = byte(block >> 16)
		blockIndex[2] = byte(block >> 8)
		blockIndex[3] = byte(block)
		mac := hmac.New(newHash, password)
		_, _ = mac.Write(salt)
		_, _ = mac.Write(blockIndex[:])
		u := mac.Sum(nil)
		acc := make([]byte, hashLen)
		copy(acc, u)
		for i := 1; i < iterations; i++ {
			mac.Reset()
			_, _ = mac.Write(u)
			u = mac.Sum(u[:0])
			for j := range acc {
				acc[j] ^= u[j]
			}
		}
		out = append(out, acc...)
	}
	return out[:keyLen]
}
