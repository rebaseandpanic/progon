# image-build

The e2e project of a kind with `image_build`: its one check, `checks/image.sh`, passes only in the image built from
the folders `.progon/images/base` and `.progon/images/app` (e2e/.progon/images), which e2e_check commits beside the
profile in the row's own tree, with a new file in `base` each set so the image's key is one no VM has.
