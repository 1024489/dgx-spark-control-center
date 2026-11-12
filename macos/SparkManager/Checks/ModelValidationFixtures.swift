// 来自本地Python协议替身，不含真实设备或凭据。
let modelValidationFixtureJSON = #"""
{
  "checkpoints": {
    "model-admitted": {
      "active": true,
      "at": 1794507205.407476,
      "blocked": true,
      "boot_id": "11111111-2222-3333-4444-555555555555",
      "memory": {
        "available": 122406567936,
        "total": 128849018880
      },
      "observed_at": 1794507205.405396,
      "plan_sha256": "8398efda42b6e33d11fdf2f099dd920ecc920697e5db6871d908c0e0c1b5b157",
      "running": 0,
      "waiting": 0
    },
    "model-entry-before": {
      "blocked": false,
      "boot_id": "11111111-2222-3333-4444-555555555555",
      "observed_at": 1794507205.4030669
    },
    "model-entry-restored": {
      "blocked": false,
      "boot_id": "11111111-2222-3333-4444-555555555555"
    },
    "model-intent:block": {
      "request": {
        "id": "2769363f462345f0bdcaf3a44e58d85c",
        "method": "action",
        "params": {
          "action_id": "7f6a1c6a45fe4664baf4b8ff5fcd2e75",
          "expected_boot": "11111111-2222-3333-4444-555555555555",
          "generation": "owner-one",
          "node_id": "n1",
          "operation": "block",
          "require_blocked": false,
          "target": "all",
          "task_id": "1ebdfcc4991a4ef6975b1e0d92e9caf5"
        },
        "version": 1
      },
      "started_at": 1794507205.404157
    },
    "model-intent:open": {
      "request": {
        "id": "2677ef100ad44944bef133c8b8d15d7e",
        "method": "action",
        "params": {
          "action_id": "691565e1034f4d4d9c6b53469827e087",
          "expected_boot": "11111111-2222-3333-4444-555555555555",
          "generation": "owner-one",
          "node_id": "n1",
          "operation": "open",
          "require_blocked": true,
          "target": "all",
          "task_id": "1ebdfcc4991a4ef6975b1e0d92e9caf5"
        },
        "version": 1
      },
      "started_at": 1794507205.411075
    },
    "model-intent:probe": {
      "request": {
        "id": "4d4cbc85b793418ab57383b83d44bb58",
        "method": "model.probe",
        "params": {
          "action_id": "9a70a37454e24608a1e8b8ddc3a6f6f6",
          "expected_boot": "11111111-2222-3333-4444-555555555555",
          "generation": "owner-one",
          "manifest_sha256": "4c281ceb8f9080e67fa6d2f56a8bae6d8610138c349778d516df50437a94aa8e",
          "node_id": "n1",
          "profile": {
            "engine_args": {
              "distributed_executor_backend": "uni",
              "dtype": "auto",
              "enable_prefix_caching": false,
              "enforce_eager": true,
              "gpu_memory_utilization": 0.7,
              "limit_mm_per_prompt": {
                "image": 0,
                "video": 0
              },
              "max_model_len": 65536,
              "max_num_seqs": 1,
              "model": "/model",
              "pipeline_parallel_size": 1,
              "tensor_parallel_size": 1,
              "trust_remote_code": false
            },
            "node_id": "n1",
            "target_parameters": {
              "distributed_executor_backend": "uni",
              "gpu_memory_utilization": 0.7,
              "max_model_len": 65536,
              "model": "/models/actual"
            },
            "test": {
              "expected": "2",
              "max_tokens": 8,
              "prompt": "1 + 1 =",
              "seed": 0,
              "temperature": 0
            },
            "version": 1
          },
          "source": {
            "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
            "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "model_config_file_identity": {
              "device": 1,
              "inode": 2,
              "mtime_ns": 1000,
              "size": 100
            },
            "model_config_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
          },
          "task_id": "1ebdfcc4991a4ef6975b1e0d92e9caf5"
        },
        "version": 1
      },
      "started_at": 1794507205.409017
    },
    "model-node:block": {
      "kind": "accepted",
      "value": {
        "ok": true
      }
    },
    "model-node:open": {
      "kind": "accepted",
      "value": {
        "ok": true
      }
    },
    "model-node:probe": {
      "kind": "result",
      "value": {
        "action_id": "9a70a37454e24608a1e8b8ddc3a6f6f6",
        "boot_id": "11111111-2222-3333-4444-555555555555",
        "cleanup_confirmed": true,
        "container_id": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
        "deployable": false,
        "deployment_verified": false,
        "generation": "owner-one",
        "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "inference_confirmed": true,
        "manifest_sha256": "4c281ceb8f9080e67fa6d2f56a8bae6d8610138c349778d516df50437a94aa8e",
        "model_loaded": true,
        "node_id": "n1",
        "origin": "isolated_model_validation",
        "probe": {
          "answer": "2",
          "answer_matches": true,
          "deployable": false,
          "deployment_verified": false,
          "device": {
            "capability": [
              12,
              1
            ],
            "free_before_bytes": 122406567936,
            "name": "NVIDIA GB10",
            "total_bytes": 128849018880
          },
          "engine_device": "cuda",
          "error_type": null,
          "generated_tokens": 1,
          "gpu_operation_confirmed": true,
          "inference_confirmed": true,
          "model_config_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
          "model_loaded": true,
          "origin": "isolated_model_inference",
          "reason": null,
          "status": "succeeded",
          "torch_version": "2.15.0",
          "version": 1,
          "vllm_version": "0.31.0"
        },
        "profile_sha256": "debe42c14a35ee9180abf878a2632dc2307a307066324f518c4bd859ff6f1b1f",
        "reason": null,
        "source": {
          "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
          "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
          "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "model_config_file_identity": {
            "device": 1,
            "inode": 2,
            "mtime_ns": 1000,
            "size": 100
          },
          "model_config_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
        },
        "status": "succeeded",
        "task_id": "1ebdfcc4991a4ef6975b1e0d92e9caf5",
        "version": 1
      }
    },
    "model-plan": {
      "control_generation": "owner-one",
      "expires_at": 1794507805.389201,
      "node_id": "n1",
      "plan_sha256": "8398efda42b6e33d11fdf2f099dd920ecc920697e5db6871d908c0e0c1b5b157",
      "recipe_id": "d9c681cdd8ca4c5c87838c982721ce34",
      "recipe_sha256": "d4ce0ef7dcfc1c405f2b7b1d692737c112d9e55dbe8820453f67e28d29688f99",
      "revision": 2,
      "runtime_plan": {
        "assessment_plan": {
          "baseline_sha256": "f5bec3c0fd64d4b30346f77658ebebb199315db6f8eab368fb65384819cbbd67",
          "baseline_task_id": "0ab657297fd04307abaa57d896f30e39",
          "file_plan": {
            "baseline_task_id": "0ab657297fd04307abaa57d896f30e39",
            "catalog_revision": 1,
            "mode": "compare",
            "nodes": {
              "n1": {
                "binding": "qwen",
                "expected": {
                  "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                  "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
                  "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                  "model_config_file_identity": {
                    "device": 1,
                    "inode": 2,
                    "mtime_ns": 1000,
                    "size": 100
                  },
                  "model_config_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
                },
                "manifest": {
                  "files": [
                    {
                      "identity": {
                        "ctime_ns": 4,
                        "device": 1,
                        "inode": 2,
                        "mtime_ns": 3,
                        "size": 16
                      },
                      "name": "model.safetensors",
                      "size": 16
                    }
                  ],
                  "format": "safetensors_single",
                  "index": null,
                  "manifest_sha256": "4c281ceb8f9080e67fa6d2f56a8bae6d8610138c349778d516df50437a94aa8e",
                  "source": {
                    "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
                    "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "model_config_file_identity": {
                      "device": 1,
                      "inode": 2,
                      "mtime_ns": 1000,
                      "size": 100
                    },
                    "model_config_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
                  },
                  "total_bytes": 16,
                  "trusted_source": false,
                  "version": 1,
                  "weights_verified": false
                },
                "transport_pin": "0000000000000000000000000000000000000000000000000000000000000000"
              }
            },
            "plan_sha256": "5d178a65b8da072902f8999e3a46aa03d0f41a4f0ba9ebbae10a3efac1c04012",
            "recipe_id": "d9c681cdd8ca4c5c87838c982721ce34",
            "revision": 2,
            "service_id": "chat1",
            "source_fingerprint": "a0acabe3787afd6cd7636169ce874ae397a05998651a77d4b97b56be022750ee",
            "source_id": "f8898c434e6c4bb3b4b1f11da5765176",
            "source_revision": 1,
            "total_bytes": 16,
            "trusted_source": false,
            "version": 1
          },
          "plan_sha256": "fa0d9881e73be3745949c70b4602fbd59522236dfb516d7e49997d76d3bb89a5",
          "recipe_id": "d9c681cdd8ca4c5c87838c982721ce34",
          "recipe_sha256": "d4ce0ef7dcfc1c405f2b7b1d692737c112d9e55dbe8820453f67e28d29688f99",
          "revision": 2,
          "rules_version": 2,
          "version": 1
        },
        "assessment_sha256": "2735e46e9bcdf866d28a7dde8e6232e1f8f9f36feeb727eefdbbfc2af9b54e0a",
        "assessment_task_id": "c8b20fbb8b9c4d0e93b69a537c9d217d",
        "control_generation": "owner-one",
        "expires_at": 1794507805.389201,
        "nodes": {
          "n1": {
            "component_digest": "2222222222222222222222222222222222222222222222222222222222222222",
            "expected_boot": "11111111-2222-3333-4444-555555555555",
            "source": {
              "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
              "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
              "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            },
            "transport_pin": "1111111111111111111111111111111111111111111111111111111111111111"
          }
        },
        "plan_sha256": "9f1e4f8bbe3784d0fb62448f68a1f48548296491715fce0c5aea78d9c2644b16",
        "recipe_id": "d9c681cdd8ca4c5c87838c982721ce34",
        "recipe_sha256": "d4ce0ef7dcfc1c405f2b7b1d692737c112d9e55dbe8820453f67e28d29688f99",
        "requirements": {
          "nodes": {
            "n1": {
              "backend": "uni",
              "optional_packages": [
                "ray"
              ],
              "required_packages": [
                "vllm",
                "torch",
                "transformers"
              ]
            }
          },
          "rules_version": 1
        },
        "revision": 2,
        "source_id": "f8898c434e6c4bb3b4b1f11da5765176",
        "version": 2
      },
      "runtime_sha256": "e4699ec4723173bd0775ae7a1332e5fbcef69c82e2bea2688a4484d4600522a3",
      "runtime_task_id": "67a79d3845ae41498d09d4567acdc41e",
      "source_id": "f8898c434e6c4bb3b4b1f11da5765176",
      "spec": {
        "component_digest": "9999999999999999999999999999999999999999999999999999999999999999",
        "expected_boot": "11111111-2222-3333-4444-555555555555",
        "manifest_sha256": "4c281ceb8f9080e67fa6d2f56a8bae6d8610138c349778d516df50437a94aa8e",
        "profile": {
          "engine_args": {
            "distributed_executor_backend": "uni",
            "dtype": "auto",
            "enable_prefix_caching": false,
            "enforce_eager": true,
            "gpu_memory_utilization": 0.7,
            "limit_mm_per_prompt": {
              "image": 0,
              "video": 0
            },
            "max_model_len": 65536,
            "max_num_seqs": 1,
            "model": "/model",
            "pipeline_parallel_size": 1,
            "tensor_parallel_size": 1,
            "trust_remote_code": false
          },
          "node_id": "n1",
          "target_parameters": {
            "distributed_executor_backend": "uni",
            "gpu_memory_utilization": 0.7,
            "max_model_len": 65536,
            "model": "/models/actual"
          },
          "test": {
            "expected": "2",
            "max_tokens": 8,
            "prompt": "1 + 1 =",
            "seed": 0,
            "temperature": 0
          },
          "version": 1
        },
        "source": {
          "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
          "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
          "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "model_config_file_identity": {
            "device": 1,
            "inode": 2,
            "mtime_ns": 1000,
            "size": 100
          },
          "model_config_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
        },
        "transport_pin": "8888888888888888888888888888888888888888888888888888888888888888"
      },
      "version": 1
    },
    "model-result": {
      "checked_at": 1794507205.409017,
      "cleanup_confirmed": true,
      "completed_at": 1794507205.4131682,
      "deployable": false,
      "deployment_verified": false,
      "entry_restored": true,
      "expires_at": 1794507805.409017,
      "inference_confirmed": true,
      "model_loaded": true,
      "node": {
        "kind": "result",
        "value": {
          "action_id": "9a70a37454e24608a1e8b8ddc3a6f6f6",
          "boot_id": "11111111-2222-3333-4444-555555555555",
          "cleanup_confirmed": true,
          "container_id": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
          "deployable": false,
          "deployment_verified": false,
          "generation": "owner-one",
          "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "inference_confirmed": true,
          "manifest_sha256": "4c281ceb8f9080e67fa6d2f56a8bae6d8610138c349778d516df50437a94aa8e",
          "model_loaded": true,
          "node_id": "n1",
          "origin": "isolated_model_validation",
          "probe": {
            "answer": "2",
            "answer_matches": true,
            "deployable": false,
            "deployment_verified": false,
            "device": {
              "capability": [
                12,
                1
              ],
              "free_before_bytes": 122406567936,
              "name": "NVIDIA GB10",
              "total_bytes": 128849018880
            },
            "engine_device": "cuda",
            "error_type": null,
            "generated_tokens": 1,
            "gpu_operation_confirmed": true,
            "inference_confirmed": true,
            "model_config_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
            "model_loaded": true,
            "origin": "isolated_model_inference",
            "reason": null,
            "status": "succeeded",
            "torch_version": "2.15.0",
            "version": 1,
            "vllm_version": "0.31.0"
          },
          "profile_sha256": "debe42c14a35ee9180abf878a2632dc2307a307066324f518c4bd859ff6f1b1f",
          "reason": null,
          "source": {
            "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
            "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "model_config_file_identity": {
              "device": 1,
              "inode": 2,
              "mtime_ns": 1000,
              "size": 100
            },
            "model_config_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
          },
          "status": "succeeded",
          "task_id": "1ebdfcc4991a4ef6975b1e0d92e9caf5",
          "version": 1
        }
      },
      "outcome": "model_inference_confirmed",
      "plan_sha256": "8398efda42b6e33d11fdf2f099dd920ecc920697e5db6871d908c0e0c1b5b157",
      "reason": null,
      "recipe_id": "d9c681cdd8ca4c5c87838c982721ce34",
      "revision": 2,
      "runtime_task_id": "67a79d3845ae41498d09d4567acdc41e",
      "version": 1
    }
  },
  "recipe": {
    "deployable": false,
    "description": "",
    "id": "d9c681cdd8ca4c5c87838c982721ce34",
    "name": "明确后端配方",
    "overrides": {
      "n1": {
        "distributed_executor_backend": "uni"
      }
    },
    "parameters": {
      "n1": {
        "distributed_executor_backend": "uni",
        "gpu_memory_utilization": 0.7,
        "max_model_len": 65536,
        "model": "/models/actual"
      }
    },
    "policy": {
      "actions": [
        "start",
        "stop"
      ],
      "allocations": {
        "n1": {
          "fraction": 0.6
        }
      },
      "claims": {
        "n1.gpu": "qwen"
      },
      "depends_on": [],
      "members": {
        "n1": "qwen"
      },
      "node": "n1",
      "node_roles": {
        "n1": "spark"
      },
      "protected": false
    },
    "protected": false,
    "revision": 2,
    "service_id": "chat1",
    "source": {
      "actions": [
        "start",
        "stop"
      ],
      "deployable": false,
      "driver": "legacy_engine",
      "fingerprint": "a0acabe3787afd6cd7636169ce874ae397a05998651a77d4b97b56be022750ee",
      "members": {
        "n1": {
          "binding": "qwen",
          "container": "opaque-chat",
          "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
          "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
          "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "model": {
            "config_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
            "file_identity": {
              "device": 1,
              "inode": 2,
              "mtime_ns": 1000,
              "size": 100
            },
            "mount": {
              "destination": "/models",
              "read_only": true,
              "source": "/registered/models"
            },
            "resolved_model_path": "/registered/models/actual",
            "source_model_path": "/registered/models/actual"
          },
          "parameters": {
            "gpu_memory_utilization": 0.7,
            "max_model_len": 65536,
            "model": "/models/actual"
          }
        }
      },
      "observations": {
        "n1": 1794507205.3714309
      },
      "protected": false,
      "registry_revision": 1,
      "service_id": "chat1",
      "version": 1,
      "weights_verified": false
    },
    "source_confirmed_at": 1794507205.384298,
    "source_id": "f8898c434e6c4bb3b4b1f11da5765176",
    "source_revision": 1,
    "status": "draft",
    "weights_verified": false
  },
  "task": {
    "action": "verify_recipe_model",
    "actor": "uid:501",
    "created_at": 1794507205.4001842,
    "id": "1ebdfcc4991a4ef6975b1e0d92e9caf5",
    "idem_key": "model",
    "payload": {
      "control_generation": "owner-one",
      "plan_sha256": "8398efda42b6e33d11fdf2f099dd920ecc920697e5db6871d908c0e0c1b5b157",
      "recipe_id": "d9c681cdd8ca4c5c87838c982721ce34",
      "revision": 2,
      "runtime_task_id": "67a79d3845ae41498d09d4567acdc41e"
    },
    "status": "succeeded"
  }
}
"""#
