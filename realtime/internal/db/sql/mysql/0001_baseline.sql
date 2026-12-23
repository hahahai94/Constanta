-- Baseline schema owned by the Go realtime/API service (MySQL 8 / MariaDB).
-- Every statement is idempotent so an existing Django-migrated database can
-- adopt Go schema ownership without dropping or rewriting any rows.

CREATE TABLE IF NOT EXISTS users (
	id bigint NOT NULL AUTO_INCREMENT PRIMARY KEY,
	password varchar(128) NOT NULL,
	last_login datetime(6) NULL,
	is_superuser tinyint(1) NOT NULL,
	username varchar(25) NOT NULL UNIQUE,
	first_name varchar(150) NOT NULL,
	last_name varchar(150) NOT NULL,
	email varchar(254) NOT NULL,
	is_staff tinyint(1) NOT NULL,
	is_active tinyint(1) NOT NULL,
	date_joined datetime(6) NOT NULL,
	nick varchar(35) NULL UNIQUE,
	avatar varchar(100) NULL,
	bio longtext NOT NULL,
	last_seen datetime(6) NULL,
	ban_reason longtext NOT NULL,
	banned_at datetime(6) NULL,
	api_key_hash varchar(64) NULL UNIQUE,
	api_key_prefix varchar(16) NOT NULL,
	is_bot tinyint(1) NOT NULL,
	banned_by_id bigint NULL,
	bot_owner_id bigint NULL,
	CONSTRAINT fk_users_banned_by FOREIGN KEY (banned_by_id) REFERENCES users (id) ON DELETE SET NULL,
	CONSTRAINT fk_users_bot_owner FOREIGN KEY (bot_owner_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS users_bannedip (
	id bigint NOT NULL AUTO_INCREMENT PRIMARY KEY,
	ip_address char(39) NOT NULL UNIQUE,
	reason longtext NOT NULL,
	banned_at datetime(6) NOT NULL,
	banned_by_id bigint NULL,
	CONSTRAINT fk_users_bannedip_banned_by FOREIGN KEY (banned_by_id) REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS device_tokens (
	id char(32) NOT NULL PRIMARY KEY,
	name varchar(100) NOT NULL,
	platform varchar(32) NOT NULL,
	token_hash varchar(64) NOT NULL UNIQUE,
	token_prefix varchar(20) NOT NULL,
	scopes json NOT NULL,
	created_at datetime(6) NOT NULL,
	last_used_at datetime(6) NULL,
	expires_at datetime(6) NULL,
	revoked_at datetime(6) NULL,
	user_id bigint NOT NULL,
	CONSTRAINT fk_device_tokens_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS django_session (
	session_key varchar(40) NOT NULL PRIMARY KEY,
	session_data longtext NOT NULL,
	expire_date datetime(6) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS groups (
	id char(32) NOT NULL PRIMARY KEY,
	name varchar(100) NOT NULL,
	description longtext NOT NULL,
	created_at datetime(6) NOT NULL,
	updated_at datetime(6) NOT NULL,
	owner_id bigint NOT NULL,
	avatar varchar(100) NULL,
	CONSTRAINT fk_groups_owner FOREIGN KEY (owner_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS channels (
	id char(32) NOT NULL PRIMARY KEY,
	name varchar(100) NOT NULL,
	description longtext NOT NULL,
	is_private tinyint(1) NOT NULL,
	created_at datetime(6) NOT NULL,
	updated_at datetime(6) NOT NULL,
	owner_id bigint NOT NULL,
	invite_token char(32) NOT NULL UNIQUE,
	avatar varchar(100) NULL,
	CONSTRAINT fk_channels_owner FOREIGN KEY (owner_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS messages (
	id char(32) NOT NULL PRIMARY KEY,
	mentions longtext NOT NULL,
	content longtext NOT NULL,
	attachment_type varchar(20) NOT NULL,
	attachment varchar(100) NULL,
	attachment_hash varchar(64) NOT NULL,
	attachment_original_name varchar(255) NOT NULL,
	attachment_size bigint NOT NULL,
	is_read tinyint(1) NOT NULL,
	is_deleted tinyint(1) NOT NULL,
	created_at datetime(6) NOT NULL,
	updated_at datetime(6) NOT NULL,
	group_id char(32) NULL,
	receiver_id bigint NULL,
	sender_id bigint NOT NULL,
	channel_id char(32) NULL,
	reply_to_id char(32) NULL,
	CONSTRAINT message_single_recipient_check CHECK (
		(channel_id IS NULL AND group_id IS NULL AND receiver_id IS NOT NULL)
		OR (channel_id IS NULL AND group_id IS NOT NULL AND receiver_id IS NULL)
		OR (channel_id IS NOT NULL AND group_id IS NULL AND receiver_id IS NULL)
	),
	CONSTRAINT fk_messages_group FOREIGN KEY (group_id) REFERENCES groups (id) ON DELETE CASCADE,
	CONSTRAINT fk_messages_receiver FOREIGN KEY (receiver_id) REFERENCES users (id) ON DELETE CASCADE,
	CONSTRAINT fk_messages_sender FOREIGN KEY (sender_id) REFERENCES users (id) ON DELETE CASCADE,
	CONSTRAINT fk_messages_channel FOREIGN KEY (channel_id) REFERENCES channels (id) ON DELETE CASCADE,
	CONSTRAINT fk_messages_reply_to FOREIGN KEY (reply_to_id) REFERENCES messages (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS group_members (
	id bigint NOT NULL AUTO_INCREMENT PRIMARY KEY,
	role varchar(20) NOT NULL,
	joined_at datetime(6) NOT NULL,
	group_id char(32) NOT NULL,
	user_id bigint NOT NULL,
	permissions json NOT NULL,
	CONSTRAINT group_members_group_id_user_id_uniq UNIQUE (group_id, user_id),
	CONSTRAINT fk_group_members_group FOREIGN KEY (group_id) REFERENCES groups (id) ON DELETE CASCADE,
	CONSTRAINT fk_group_members_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS channel_members (
	id bigint NOT NULL AUTO_INCREMENT PRIMARY KEY,
	role varchar(20) NOT NULL,
	joined_at datetime(6) NOT NULL,
	channel_id char(32) NOT NULL,
	user_id bigint NOT NULL,
	CONSTRAINT channel_members_channel_id_user_id_uniq UNIQUE (channel_id, user_id),
	CONSTRAINT fk_channel_members_channel FOREIGN KEY (channel_id) REFERENCES channels (id) ON DELETE CASCADE,
	CONSTRAINT fk_channel_members_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS direct_conversations (
	id bigint NOT NULL AUTO_INCREMENT PRIMARY KEY,
	last_at datetime(6) NULL,
	last_message_id char(32) NULL,
	user_high_id bigint NOT NULL,
	user_low_id bigint NOT NULL,
	CONSTRAINT uniq_direct_conversation_pair UNIQUE (user_low_id, user_high_id),
	CONSTRAINT direct_conversation_ordered_pair CHECK (user_low_id < user_high_id),
	CONSTRAINT fk_direct_conversations_last_message FOREIGN KEY (last_message_id) REFERENCES messages (id) ON DELETE SET NULL,
	CONSTRAINT fk_direct_conversations_user_high FOREIGN KEY (user_high_id) REFERENCES users (id) ON DELETE CASCADE,
	CONSTRAINT fk_direct_conversations_user_low FOREIGN KEY (user_low_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS notifications (
	id char(32) NOT NULL PRIMARY KEY,
	notification_type varchar(20) NOT NULL,
	title varchar(200) NOT NULL,
	message longtext NOT NULL,
	url varchar(500) NOT NULL,
	is_read tinyint(1) NOT NULL,
	created_at datetime(6) NOT NULL,
	related_message_id char(32) NULL,
	user_id bigint NOT NULL,
	conversation_key varchar(80) NOT NULL,
	unread_count int unsigned NOT NULL CHECK (unread_count >= 0),
	updated_at datetime(6) NOT NULL,
	unread_slot varchar(8) NULL,
	CONSTRAINT uniq_unread_slot_notification UNIQUE (user_id, conversation_key, unread_slot),
	CONSTRAINT fk_notifications_related_message FOREIGN KEY (related_message_id) REFERENCES messages (id) ON DELETE CASCADE,
	CONSTRAINT fk_notifications_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS message_client_requests (
	id bigint NOT NULL AUTO_INCREMENT PRIMARY KEY,
	client_key varchar(64) NOT NULL,
	created_at datetime(6) NOT NULL,
	message_id char(32) NOT NULL,
	user_id bigint NOT NULL,
	CONSTRAINT uniq_message_client_request UNIQUE (user_id, client_key),
	CONSTRAINT fk_message_client_requests_message FOREIGN KEY (message_id) REFERENCES messages (id) ON DELETE CASCADE,
	CONSTRAINT fk_message_client_requests_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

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
