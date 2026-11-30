# R2 storage cutover

Supabase keeps the existing database, authentication, commerce and print queue. The
default file backend remains Supabase until Railway explicitly sets
`FILE_STORAGE_BACKEND=r2`.

Configure `R2_S3_ENDPOINT`, `R2_S3_ACCESS_KEY_ID` and `R2_S3_SECRET_ACCESS_KEY`
as deployment settings. Limit the credential to object access in separate
`R2_PUBLIC_BUCKET` and `R2_PRIVATE_BUCKET` buckets. Keep both buckets private.
The website serves catalog images from the catalog bucket only, and preserves
short-lived signed order preview links and the existing authenticated and signed
print artwork paths.

1. While Supabase is still serving the site, copy the buckets with their existing
   keys and MIME types. Compare source and destination SHA-256 for each object.
   `scripts/copy_storage_to_r2.py` is read-only by default and has no overwrite
   or delete operation. Its S3 source configuration uses
   `SUPABASE_S3_ENDPOINT`, `SUPABASE_S3_REGION`, `SUPABASE_S3_ACCESS_KEY_ID`
   and `SUPABASE_S3_SECRET_ACCESS_KEY`. Read from source only.
2. Test with isolated orders, legacy public asset URLs, templates, pending image
   sources, 720 DPI artwork, admin preview authorization and fake printer
   downloads. Leave the production mode at its default until the checks pass.
3. Set `R2_ROLLBACK_MIRROR=true` when activating `FILE_STORAGE_BACKEND=r2`. The
   site reads R2 first, uses Supabase only for a missing object, and saves
   successful writes to both providers. Repeat the copy across the rollout
   to reconcile writes from the retiring process. Verify the first organic
   order and confirm the long-lived deployment uses its own scoped credential.
4. While the mirror is active, switch back to `FILE_STORAGE_BACKEND=supabase`
   to roll back. Keep the storage-aware app version to serve catalog URLs
   already written by R2. After disabling the mirror, reconcile R2-only
   writes before changing the backend. Retain Supabase objects until separate
   cleanup approval.
