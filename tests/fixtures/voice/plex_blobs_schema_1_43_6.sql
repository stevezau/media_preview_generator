-- com.plexapp.plugins.library.blobs.db, the blobs table and its indexes (Plex 1.43.6.11212).
CREATE TABLE 'blobs' ('id' INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL, 'blob' blob, 'linked_type' varchar(255), 'linked_id' integer, 'linked_guid' varchar(255), 'created_at' dt_integer(8), 'blob_type' integer);
CREATE INDEX 'index_blobs_on_linked_type' ON 'blobs' ('linked_type');
CREATE UNIQUE INDEX 'index_blobs_on_linked_type_linked_id_and_blob_type' ON 'blobs' ('linked_type', 'linked_id', 'blob_type');
CREATE UNIQUE INDEX 'index_blobs_on_linked_type_linked_guid_and_blob_type' ON 'blobs' ('linked_type', 'linked_guid', 'blob_type');
