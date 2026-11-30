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
3. At cutover, briefly pause image-producing writes or use an isolated maintenance
   window. Repeat the copy to reconcile changes since the initial inventory,
   make sure all image consumers use the same backend and verify the first
   organic order. Confirm production reads do not use the temporary copy
   credential.
4. Before R2 receives writes, rollback can restore the previous backend directly.
   After R2 receives writes, keep the R2 data until new and changed object keys
   have been reconciled back to Supabase. Do not flip the backend while new
   orders depend on R2-only art. Keep the original objects until cutover
   acceptance, a verified retained copy and explicit cleanup approval.
