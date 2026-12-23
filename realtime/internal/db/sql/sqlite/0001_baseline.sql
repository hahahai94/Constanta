-- Baseline schema owned by the Go realtime/API service.
-- Every statement is idempotent so an existing Django-migrated database can
-- adopt Go schema ownership without dropping or rewriting any rows.

CREATE TABLE IF NOT EXISTS users (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	password varchar(128) NOT NULL,
	last_login datetime NULL,
	is_superuser bool NOT NULL,
	username varchar(25) NOT NULL UNIQUE,
	first_name varchar(150) NOT NULL,
	last_name varchar(150) NOT NULL,
	email varchar(254) NOT NULL,
	is_staff bool NOT NULL,
	is_active bool NOT NULL,
	date_joined datetime NOT NULL,
	nick varchar(35) NULL UNIQUE,
	avatar varchar(100) NULL,
	bio text NOT NULL,
	last_seen datetime NULL,
	ban_reason text NOT NULL,
	banned_at datetime NULL,
	api_key_hash varchar(64) NULL UNIQUE,
	api_key_prefix varchar(16) NOT NULL,
	is_bot bool NOT NULL,
	banned_by_id bigint NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	bot_owner_id bigint NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE IF NOT EXISTS users_bannedip (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	ip_address char(39) NOT NULL UNIQUE,
	reason text NOT NULL,
	banned_at datetime NOT NULL,
	banned_by_id bigint NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE IF NOT EXISTS device_tokens (
	id char(32) NOT NULL PRIMARY KEY,
	name varchar(100) NOT NULL,
	platform varchar(32) NOT NULL,
	token_hash varchar(64) NOT NULL UNIQUE,
	token_prefix varchar(20) NOT NULL,
	scopes text NOT NULL CHECK (JSON_VALID(scopes) OR scopes IS NULL),
	created_at datetime NOT NULL,
	last_used_at datetime NULL,
	expires_at datetime NULL,
	revoked_at datetime NULL,
	user_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE IF NOT EXISTS django_session (
	session_key varchar(40) NOT NULL PRIMARY KEY,
	session_data text NOT NULL,
	expire_date datetime NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
	id char(32) NOT NULL PRIMARY KEY,
	name varchar(100) NOT NULL,
	description text NOT NULL,
	created_at datetime NOT NULL,
	updated_at datetime NOT NULL,
	owner_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	avatar varchar(100) NULL
);

CREATE TABLE IF NOT EXISTS channels (
	id char(32) NOT NULL PRIMARY KEY,
	name varchar(100) NOT NULL,
	description text NOT NULL,
	is_private bool NOT NULL,
	created_at datetime NOT NULL,
	updated_at datetime NOT NULL,
	owner_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	invite_token char(32) NOT NULL UNIQUE,
	avatar varchar(100) NULL
);

CREATE TABLE IF NOT EXISTS messages (
	id char(32) NOT NULL PRIMARY KEY,
	mentions text NOT NULL,
	content text NOT NULL,
	attachment_type varchar(20) NOT NULL,
	attachment varchar(100) NULL,
	attachment_hash varchar(64) NOT NULL,
	attachment_original_name varchar(255) NOT NULL,
	attachment_size bigint NOT NULL,
	is_read bool NOT NULL,
	is_deleted bool NOT NULL,
	created_at datetime NOT NULL,
	updated_at datetime NOT NULL,
	group_id char(32) NULL REFERENCES groups (id) DEFERRABLE INITIALLY DEFERRED,
	receiver_id bigint NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	sender_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	channel_id char(32) NULL REFERENCES channels (id) DEFERRABLE INITIALLY DEFERRED,
	reply_to_id char(32) NULL REFERENCES messages (id) DEFERRABLE INITIALLY DEFERRED,
	CONSTRAINT message_single_recipient_check CHECK (
		(channel_id IS NULL AND group_id IS NULL AND receiver_id IS NOT NULL)
		OR (channel_id IS NULL AND group_id IS NOT NULL AND receiver_id IS NULL)
		OR (channel_id IS NOT NULL AND group_id IS NULL AND receiver_id IS NULL)
	)
);

CREATE TABLE IF NOT EXISTS group_members (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	role varchar(20) NOT NULL,
	joined_at datetime NOT NULL,
	group_id char(32) NOT NULL REFERENCES groups (id) DEFERRABLE INITIALLY DEFERRED,
	user_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	permissions text NOT NULL CHECK (JSON_VALID(permissions) OR permissions IS NULL),
	CONSTRAINT group_members_group_id_user_id_uniq UNIQUE (group_id, user_id)
);

CREATE TABLE IF NOT EXISTS channel_members (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	role varchar(20) NOT NULL,
	joined_at datetime NOT NULL,
	channel_id char(32) NOT NULL REFERENCES channels (id) DEFERRABLE INITIALLY DEFERRED,
	user_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	CONSTRAINT channel_members_channel_id_user_id_uniq UNIQUE (channel_id, user_id)
);

CREATE TABLE IF NOT EXISTS direct_conversations (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	last_at datetime NULL,
	last_message_id char(32) NULL REFERENCES messages (id) DEFERRABLE INITIALLY DEFERRED,
	user_high_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	user_low_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	CONSTRAINT uniq_direct_conversation_pair UNIQUE (user_low_id, user_high_id),
	CONSTRAINT direct_conversation_ordered_pair CHECK (user_low_id < user_high_id)
);

CREATE TABLE IF NOT EXISTS notifications (
	id char(32) NOT NULL PRIMARY KEY,
	notification_type varchar(20) NOT NULL,
	title varchar(200) NOT NULL,
	message text NOT NULL,
	url varchar(500) NOT NULL,
	is_read bool NOT NULL,
	created_at datetime NOT NULL,
	related_message_id char(32) NULL REFERENCES messages (id) DEFERRABLE INITIALLY DEFERRED,
	user_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	conversation_key varchar(80) NOT NULL,
	unread_count integer unsigned NOT NULL CHECK (unread_count >= 0),
	updated_at datetime NOT NULL,
	unread_slot varchar(8) NULL,
	CONSTRAINT uniq_unread_slot_notification UNIQUE (user_id, conversation_key, unread_slot)
);

CREATE TABLE IF NOT EXISTS message_client_requests (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	client_key varchar(64) NOT NULL,
	created_at datetime NOT NULL,
	message_id char(32) NOT NULL REFERENCES messages (id) DEFERRABLE INITIALLY DEFERRED,
	user_id bigint NOT NULL REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED,
	CONSTRAINT uniq_message_client_request UNIQUE (user_id, client_key)
);

CREATE INDEX IF NOT EXISTS users_last_seen_775b34b7 ON users (last_seen);
CREATE INDEX IF NOT EXISTS users_banned_by_id_c3fceb9b ON users (banned_by_id);
CREATE INDEX IF NOT EXISTS users_bot_owner_id_8b197a00 ON users (bot_owner_id);
CREATE INDEX IF NOT EXISTS users_bannedip_banned_by_id_16719c83 ON users_bannedip (banned_by_id);
CREATE INDEX IF NOT EXISTS device_tokens_user_id_e45e697f ON device_tokens (user_id);
CREATE INDEX IF NOT EXISTS device_toke_user_id_14e6ed_idx ON device_tokens (user_id, revoked_at);
CREATE INDEX IF NOT EXISTS django_session_expire_date_a5c62663 ON django_session (expire_date);
CREATE INDEX IF NOT EXISTS groups_owner_id_efaa7f9a ON groups (owner_id);
CREATE INDEX IF NOT EXISTS group_members_group_id_68d06a36 ON group_members (group_id);
CREATE INDEX IF NOT EXISTS group_members_user_id_cffc0595 ON group_members (user_id);
CREATE INDEX IF NOT EXISTS channels_owner_id_af0cca74 ON channels (owner_id);
CREATE INDEX IF NOT EXISTS channel_members_channel_id_8e7ba705 ON channel_members (channel_id);
CREATE INDEX IF NOT EXISTS channel_members_user_id_8c745b45 ON channel_members (user_id);
CREATE INDEX IF NOT EXISTS messages_attachm_8585a8_idx ON messages (attachment_hash);
CREATE INDEX IF NOT EXISTS messages_channel_id_e10ba908 ON messages (channel_id);
CREATE INDEX IF NOT EXISTS messages_group_id_0fd96228 ON messages (group_id);
CREATE INDEX IF NOT EXISTS messages_receiver_id_874b4e0a ON messages (receiver_id);
CREATE INDEX IF NOT EXISTS messages_reply_to_id_59eac9e3 ON messages (reply_to_id);
CREATE INDEX IF NOT EXISTS messages_sender_id_dc5a0bbd ON messages (sender_id);
CREATE INDEX IF NOT EXISTS msg_channel_created_id ON messages (channel_id, created_at, id);
CREATE INDEX IF NOT EXISTS msg_direct_created_id ON messages (sender_id, receiver_id, created_at, id);
CREATE INDEX IF NOT EXISTS msg_group_created_id ON messages (group_id, created_at, id);
CREATE INDEX IF NOT EXISTS msg_received_created ON messages (receiver_id, sender_id, created_at);
CREATE INDEX IF NOT EXISTS direct_conversations_last_message_id_a7257441 ON direct_conversations (last_message_id);
CREATE INDEX IF NOT EXISTS direct_conversations_user_high_id_16b8f7bc ON direct_conversations (user_high_id);
CREATE INDEX IF NOT EXISTS direct_conversations_user_low_id_f90460ed ON direct_conversations (user_low_id);
CREATE INDEX IF NOT EXISTS direct_high_last_at ON direct_conversations (user_high_id, last_at DESC);
CREATE INDEX IF NOT EXISTS direct_low_last_at ON direct_conversations (user_low_id, last_at DESC);
CREATE INDEX IF NOT EXISTS notificatio_user_id_ee176c_idx ON notifications (user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS notificatio_user_id_c92c67_idx ON notifications (user_id, is_read, updated_at DESC);
CREATE INDEX IF NOT EXISTS notificatio_user_id_4420f5_idx ON notifications (user_id, conversation_key, is_read);
CREATE INDEX IF NOT EXISTS notifications_conversation_key_8f1ec79a ON notifications (conversation_key);
CREATE INDEX IF NOT EXISTS notifications_related_message_id_2eba9ee1 ON notifications (related_message_id);
CREATE INDEX IF NOT EXISTS notifications_user_id_468e288d ON notifications (user_id);
CREATE INDEX IF NOT EXISTS message_client_requests_created_at_b3c5da89 ON message_client_requests (created_at);
CREATE INDEX IF NOT EXISTS message_client_requests_message_id_744fc1f2 ON message_client_requests (message_id);
CREATE INDEX IF NOT EXISTS message_client_requests_user_id_2c3054fd ON message_client_requests (user_id);
