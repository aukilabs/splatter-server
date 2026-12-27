# Compute Capability

Expected Input and Output Files from each compute capability

![Shows the dependencies between splatter tasks local/global with the reconstruction server outputs.](images/splatter-task-dependencies.png)

<details>
  <summary>/splatter/colmap/v1</summary>

  DMT Rendering Job typically passes a single `refined_manifest*` URL in `inputs_cids`. The runner expands its `dataIDs` into recordings and downloads matching `colmap_*_bin` artifacts into `refined_sfm_combined`.

  ### Input
  ```bash
  # Input Files
  {job_root_path}
  ├── datasets
  │   └── {scan_id}
  │       └── Frames.mp4
  └── refined
      └── global
          └── refined_sfm_combined
              ├── cameras.bin
              ├── frames.bin
              ├── images.bin
              ├── points3D.bin
              └── rigs.bin
  ```

  ### Output
  ```bash
  # Output Files
  {job_root_path}
  └── refined
      └── splatter
          ├── splat_rot.splat    # Required, uploaded as refined_splat_<suffix> (splat_data)
          ├── preview_top.jpg    # Optional
          ├── preview_angle.jpg  # Optional
          └── preview.mp4        # Optional
  ```

  | File | Upload name before the manifest suffix | Data type |
  | --- | --- | --- |
  | `preview_top.jpg` | `refined_splat_preview_top` | `splat_preview_top` |
  | `preview_angle.jpg` | `refined_splat_preview_angle` | `splat_preview_angle` |
  | `preview.mp4` | `refined_splat_preview_video` | `splat_preview_video` |

  The runner uploads the required splat first. Each preview uses the same
  optional `_<suffix>` as the splat. The final progress message includes a
  `previews` array of successful uploads, each with a job-relative `path`,
  domain `name` and `data_type`. The field is absent if no previews succeeded.

  The renderer reads the filtered, rotated PLY in the export coordinate
  system (Y up). It blends the projected Gaussian ellipses using their
  opacity and view-independent colour. The 1024 × 1024 images look down
  from above and from a corner at 45°. The 1280 × 720 orbit holds elevation
  at 35° and scale constant over a full turn. FFmpeg receives 180 raw frames
  through stdin and writes a fast-start H.264 MP4 at 30 fps.

  This CPU preview uses at most 300,000 evenly sampled records from the
  PLY. Very dense scenes may lose fine details. A separate process has a
  five-minute budget and publishes only completed files. Preview failures
  are logged and leave the required output intact. Local and global SOG
  jobs skip this step.

  Run `python -m unittest discover -s tests -v` with the project dependencies
  and FFmpeg installed to exercise real JPEG encoding and MP4 playback.

</details>


<details>
  <summary>/splatter/local/v1</summary>

  ### Input
  ```bash
  # Input Files
  {job_root_path}
  └── datasets
      └── {scan_id}
          ├── Frames.mp4
          └── RefinedScan.zip    # COLMAP *.{bin,csv,txt}
  ```

  ### Output
  ```bash
  # Output Files
  {job_root_path}
  └── refined
      └── local
          └── {scan_id}
              └── splat
                  └── splat_{iterations}.filtered.sog    # Uploaded as local_splat_sog_<scan_id>.local_splat_sog
  ```

</details>


<details>
  <summary>/splatter/global/v1</summary>

  ### Input
  ```bash
  # Input Files
  {job_root_path}
  └── refined
      ├── global
      │   └── refined_manifest.json    # from refined_manifest* input
      └── local
          └── {scan_id}
              └── splat
                  └── splat_{iterations}.filtered.sog    # from local_splat_sog_<scan_id> (or via refined_scan_* name resolve)
  ```

  ### Output
  ```bash
  # Output Files
  {job_root_path}
  ├── refined
  │   └── global
  │       ├── coarse_partition_<size>_<x>_<z>.sog
  │       └── fine_partition_<size>_<x>_<z>.sog
  └── output
      └── splat_partition_{coarse|fine}_<size>_<x>_<z>_<manifestTimestamp>.splat_partition_sog
          # Uploaded as data_type=splat_partition_sog; manifestTimestamp from refined_manifest_* name
  ```

</details>
