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
          ├── splat_rot.splat    # Required, refined_splat_<suffix> (splat_data)
          └── preview.mp4        # Optional, refined_splat_preview_video_<suffix> (splat_preview_video)
  ```

  The renderer uses the filtered Gaussian PLY in the COLMAP coordinate system.
  Camera poses determine the up direction, with +X as the fallback when the poses
  have no consistent up vector. The orbit targets the center of the trimmed bounds.
  To limit CPU cost, the preview uses up to 400,000 Gaussians and their base
  colors, omitting view-dependent shading. Frames stream into FFmpeg. The job
  publishes the file only after decoding all 180 frames and checking for blanks.

  The runner uploads the splat first. Both names use the same manifest suffix,
  omitting the underscore and suffix when absent. After a successful video upload,
  the final progress message includes `preview_video` as in this example.

  ```json
  {
    "status": "finished",
    "capability": "/splatter/colmap/v1",
    "preview_video": {
      "path": "refined/splatter/preview.mp4",
      "name": "refined_splat_preview_video_2026-09-17_14-55-56",
      "data_type": "splat_preview_video"
    }
  }
  ```

  If rendering, encoding, validation or video upload fails, the runner omits
  `preview_video`. Rendering and validation share a five-minute timeout. A
  cancelled task or failed splat upload still stops the job.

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
