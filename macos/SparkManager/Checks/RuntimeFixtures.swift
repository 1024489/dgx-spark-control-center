// 来自本地隔离Python合约的合成数据，不含真实设备或凭据。
let runtimeFixturesJSON = #"""
{
  "legacy": {
    "checkpoints": {
      "runtime-intent:n1": {
        "request": {
          "id": "6600bbc042ce4208baad804e32a303d6",
          "method": "runtime.probe",
          "params": {
            "action_id": "ae939c3723c44a0795d00104ca2da6e2",
            "expected_boot": "11111111-2222-3333-4444-555555555555",
            "generation": "owner-one",
            "node_id": "n1",
            "source": {
              "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
              "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
              "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            },
            "task_id": "2144ad0d530f4d1e9ed4763c588b0707"
          },
          "version": 1
        },
        "started_at": 1794496359.647447
      },
      "runtime-node:n1": {
        "kind": "result",
        "value": {
          "action_id": "ae939c3723c44a0795d00104ca2da6e2",
          "boot_id": "11111111-2222-3333-4444-555555555555",
          "cleanup_confirmed": true,
          "container_id": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
          "deployable": false,
          "deployment_verified": false,
          "generation": "owner-one",
          "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "model_loaded": false,
          "node_id": "n1",
          "origin": "isolated_image_imports",
          "packages": {
            "ray": {
              "error": null,
              "imported": true,
              "module_file": "/opt/venv/lib/python3.12/site-packages/ray/__init__.py",
              "version": "1.2.3"
            },
            "torch": {
              "error": null,
              "imported": true,
              "module_file": "/opt/venv/lib/python3.12/site-packages/torch/__init__.py",
              "version": "1.2.3"
            },
            "transformers": {
              "error": null,
              "imported": true,
              "module_file": "/opt/venv/lib/python3.12/site-packages/transformers/__init__.py",
              "version": "1.2.3"
            },
            "vllm": {
              "error": null,
              "imported": true,
              "module_file": "/opt/venv/lib/python3.12/site-packages/vllm/__init__.py",
              "version": "1.2.3"
            }
          },
          "python": "3.12.4",
          "reason": null,
          "source": {
            "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
            "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
          },
          "status": "succeeded",
          "task_id": "2144ad0d530f4d1e9ed4763c588b0707",
          "torch_cuda": "13.0",
          "version": 1
        }
      },
      "runtime-plan": {
        "assessment_plan": {
          "baseline_sha256": "4d5def31bc0a0745995462a2f2111dcfabaf10c4f5c265505dbd85db5796d4eb",
          "baseline_task_id": "a1f5abff325b431fb9f41798a0c5bafa",
          "file_plan": {
            "baseline_task_id": "a1f5abff325b431fb9f41798a0c5bafa",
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
            "plan_sha256": "3e66c2a4282ab1954174977e32dc1a2289608c36d190c61a828a4c7fb06a7fb2",
            "recipe_id": "6bebf10e6f92429babbcdb08a507e0ed",
            "revision": 1,
            "service_id": "chat1",
            "source_fingerprint": "a0acabe3787afd6cd7636169ce874ae397a05998651a77d4b97b56be022750ee",
            "source_id": "ff27cd4fac4a4a9f9655a120c7c58909",
            "source_revision": 1,
            "total_bytes": 16,
            "trusted_source": false,
            "version": 1
          },
          "plan_sha256": "9c22ce00bdecfa547b17aa4e189cd55db5070eb7c5b7af0dd3448a503606e787",
          "recipe_id": "6bebf10e6f92429babbcdb08a507e0ed",
          "recipe_sha256": "4a24b04c2a97dcc18f6d4dce4ed232b02809f08897230f0604e0c145322f73fb",
          "revision": 1,
          "rules_version": 2,
          "version": 1
        },
        "assessment_sha256": "449ee31eeedb1725b027a315cd02d2caf2d17e499259d80008c8134c2c250e77",
        "assessment_task_id": "af85573975a1477cba59bd812c3da48b",
        "control_generation": "owner-one",
        "expires_at": 1794496959.639934,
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
        "plan_sha256": "0dd430493b1cc7da8d6723d479652ed7b625934bc7baba67c6d1b7b44da12471",
        "recipe_id": "6bebf10e6f92429babbcdb08a507e0ed",
        "recipe_sha256": "4a24b04c2a97dcc18f6d4dce4ed232b02809f08897230f0604e0c145322f73fb",
        "revision": 1,
        "source_id": "ff27cd4fac4a4a9f9655a120c7c58909",
        "version": 1
      },
      "runtime-result": {
        "assessment_task_id": "af85573975a1477cba59bd812c3da48b",
        "checked_at": 1794496359.647447,
        "deployable": false,
        "deployment_verified": false,
        "expires_at": 1794496959.639934,
        "model_loaded": false,
        "nodes": {
          "n1": {
            "kind": "result",
            "value": {
              "action_id": "ae939c3723c44a0795d00104ca2da6e2",
              "boot_id": "11111111-2222-3333-4444-555555555555",
              "cleanup_confirmed": true,
              "container_id": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
              "deployable": false,
              "deployment_verified": false,
              "generation": "owner-one",
              "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
              "model_loaded": false,
              "node_id": "n1",
              "origin": "isolated_image_imports",
              "packages": {
                "ray": {
                  "error": null,
                  "imported": true,
                  "module_file": "/opt/venv/lib/python3.12/site-packages/ray/__init__.py",
                  "version": "1.2.3"
                },
                "torch": {
                  "error": null,
                  "imported": true,
                  "module_file": "/opt/venv/lib/python3.12/site-packages/torch/__init__.py",
                  "version": "1.2.3"
                },
                "transformers": {
                  "error": null,
                  "imported": true,
                  "module_file": "/opt/venv/lib/python3.12/site-packages/transformers/__init__.py",
                  "version": "1.2.3"
                },
                "vllm": {
                  "error": null,
                  "imported": true,
                  "module_file": "/opt/venv/lib/python3.12/site-packages/vllm/__init__.py",
                  "version": "1.2.3"
                }
              },
              "python": "3.12.4",
              "reason": null,
              "source": {
                "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
                "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
              },
              "status": "succeeded",
              "task_id": "2144ad0d530f4d1e9ed4763c588b0707",
              "torch_cuda": "13.0",
              "version": 1
            }
          }
        },
        "outcome": "imports_confirmed",
        "plan_sha256": "0dd430493b1cc7da8d6723d479652ed7b625934bc7baba67c6d1b7b44da12471",
        "reason": null,
        "recipe_id": "6bebf10e6f92429babbcdb08a507e0ed",
        "revision": 1,
        "version": 1
      }
    },
    "plan": {
      "assessment_plan": {
        "baseline_sha256": "4d5def31bc0a0745995462a2f2111dcfabaf10c4f5c265505dbd85db5796d4eb",
        "baseline_task_id": "a1f5abff325b431fb9f41798a0c5bafa",
        "file_plan": {
          "baseline_task_id": "a1f5abff325b431fb9f41798a0c5bafa",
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
          "plan_sha256": "3e66c2a4282ab1954174977e32dc1a2289608c36d190c61a828a4c7fb06a7fb2",
          "recipe_id": "6bebf10e6f92429babbcdb08a507e0ed",
          "revision": 1,
          "service_id": "chat1",
          "source_fingerprint": "a0acabe3787afd6cd7636169ce874ae397a05998651a77d4b97b56be022750ee",
          "source_id": "ff27cd4fac4a4a9f9655a120c7c58909",
          "source_revision": 1,
          "total_bytes": 16,
          "trusted_source": false,
          "version": 1
        },
        "plan_sha256": "9c22ce00bdecfa547b17aa4e189cd55db5070eb7c5b7af0dd3448a503606e787",
        "recipe_id": "6bebf10e6f92429babbcdb08a507e0ed",
        "recipe_sha256": "4a24b04c2a97dcc18f6d4dce4ed232b02809f08897230f0604e0c145322f73fb",
        "revision": 1,
        "rules_version": 2,
        "version": 1
      },
      "assessment_sha256": "449ee31eeedb1725b027a315cd02d2caf2d17e499259d80008c8134c2c250e77",
      "assessment_task_id": "af85573975a1477cba59bd812c3da48b",
      "control_generation": "owner-one",
      "expires_at": 1794496959.639934,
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
      "plan_sha256": "0dd430493b1cc7da8d6723d479652ed7b625934bc7baba67c6d1b7b44da12471",
      "recipe_id": "6bebf10e6f92429babbcdb08a507e0ed",
      "recipe_sha256": "4a24b04c2a97dcc18f6d4dce4ed232b02809f08897230f0604e0c145322f73fb",
      "revision": 1,
      "source_id": "ff27cd4fac4a4a9f9655a120c7c58909",
      "version": 1
    },
    "recipe": {
      "deployable": false,
      "description": "",
      "id": "6bebf10e6f92429babbcdb08a507e0ed",
      "name": "RPC配方",
      "overrides": {},
      "parameters": {
        "n1": {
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
      "revision": 1,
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
          "n1": 1794496359.629519
        },
        "protected": false,
        "registry_revision": 1,
        "service_id": "chat1",
        "version": 1,
        "weights_verified": false
      },
      "source_confirmed_at": 1794496359.630052,
      "source_id": "ff27cd4fac4a4a9f9655a120c7c58909",
      "source_revision": 1,
      "status": "draft",
      "weights_verified": false
    },
    "task": {
      "action": "verify_recipe_runtime",
      "actor": "uid:501",
      "created_at": 1794496359.643368,
      "id": "2144ad0d530f4d1e9ed4763c588b0707",
      "idem_key": "runtime",
      "payload": {
        "assessment_task_id": "af85573975a1477cba59bd812c3da48b",
        "control_generation": "owner-one",
        "plan_sha256": "0dd430493b1cc7da8d6723d479652ed7b625934bc7baba67c6d1b7b44da12471",
        "recipe_id": "6bebf10e6f92429babbcdb08a507e0ed",
        "revision": 1
      },
      "status": "succeeded"
    }
  },
  "uni": {
    "checkpoints": {
      "runtime-intent:n1": {
        "request": {
          "id": "0a31dc5a21a84a17bfa92c423cb94a6e",
          "method": "runtime.probe",
          "params": {
            "action_id": "c20ad8da8b7d4d618af8aa1bde62f78a",
            "expected_boot": "11111111-2222-3333-4444-555555555555",
            "generation": "owner-one",
            "node_id": "n1",
            "source": {
              "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
              "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
              "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            },
            "task_id": "775e90a801bf4c0c96f5a35618f9cd40"
          },
          "version": 1
        },
        "started_at": 1794496359.678553
      },
      "runtime-node:n1": {
        "kind": "result",
        "value": {
          "action_id": "c20ad8da8b7d4d618af8aa1bde62f78a",
          "boot_id": "11111111-2222-3333-4444-555555555555",
          "cleanup_confirmed": true,
          "container_id": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
          "deployable": false,
          "deployment_verified": false,
          "generation": "owner-one",
          "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "model_loaded": false,
          "node_id": "n1",
          "origin": "isolated_image_imports",
          "packages": {
            "ray": {
              "error": "ModuleNotFoundError",
              "imported": false,
              "module_file": null,
              "version": null
            },
            "torch": {
              "error": null,
              "imported": true,
              "module_file": "/opt/venv/lib/python3.12/site-packages/torch/__init__.py",
              "version": "1.2.3"
            },
            "transformers": {
              "error": null,
              "imported": true,
              "module_file": "/opt/venv/lib/python3.12/site-packages/transformers/__init__.py",
              "version": "1.2.3"
            },
            "vllm": {
              "error": null,
              "imported": true,
              "module_file": "/opt/venv/lib/python3.12/site-packages/vllm/__init__.py",
              "version": "1.2.3"
            }
          },
          "python": "3.12.4",
          "reason": "imports_incomplete",
          "source": {
            "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
            "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
          },
          "status": "failed",
          "task_id": "775e90a801bf4c0c96f5a35618f9cd40",
          "torch_cuda": "13.0",
          "version": 1
        }
      },
      "runtime-plan": {
        "assessment_plan": {
          "baseline_sha256": "04a42b2d5273aaf01c9d072af5afd213652935755ba0bb6286ff713f05ef837f",
          "baseline_task_id": "cca43850349b4b8c8f738b286526fdaf",
          "file_plan": {
            "baseline_task_id": "cca43850349b4b8c8f738b286526fdaf",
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
            "plan_sha256": "520fa3d96e28f7c2cc642a0f94284a356248ef92b36e70a438962f87b472de79",
            "recipe_id": "7552a8fecc44464fa4fb11ae523022e9",
            "revision": 2,
            "service_id": "chat1",
            "source_fingerprint": "a0acabe3787afd6cd7636169ce874ae397a05998651a77d4b97b56be022750ee",
            "source_id": "435a7a128dc845fcb444b880c6fd91f9",
            "source_revision": 1,
            "total_bytes": 16,
            "trusted_source": false,
            "version": 1
          },
          "plan_sha256": "98c210ebadeac23c5df3f5ebaf97d01fa6647603d1dbf4c269775942cc398c5c",
          "recipe_id": "7552a8fecc44464fa4fb11ae523022e9",
          "recipe_sha256": "98a6cb1882988211f48e43f269bad793fc70b655de9e8436a0cd8661e375c292",
          "revision": 2,
          "rules_version": 2,
          "version": 1
        },
        "assessment_sha256": "0cda0b87ad80a433d67f1b882f7bd98c6f5ea2639375d9d9eac5f6002eb75cb0",
        "assessment_task_id": "6ee683ec8d944be6a1dc02fc4c802a0f",
        "control_generation": "owner-one",
        "expires_at": 1794496959.672223,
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
        "plan_sha256": "e47b1c5a465bb0aedefff93fb54e046b49f8ac34e4d0b141ec64736b36878c1a",
        "recipe_id": "7552a8fecc44464fa4fb11ae523022e9",
        "recipe_sha256": "98a6cb1882988211f48e43f269bad793fc70b655de9e8436a0cd8661e375c292",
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
        "source_id": "435a7a128dc845fcb444b880c6fd91f9",
        "version": 2
      },
      "runtime-result": {
        "assessment_task_id": "6ee683ec8d944be6a1dc02fc4c802a0f",
        "checked_at": 1794496359.678553,
        "dependency_checks": {
          "n1": {
            "optional_unavailable": [
              "ray"
            ],
            "probe_status": "failed",
            "required_unavailable": [],
            "status": "passed"
          }
        },
        "deployable": false,
        "deployment_verified": false,
        "expires_at": 1794496959.672223,
        "model_loaded": false,
        "nodes": {
          "n1": {
            "kind": "result",
            "value": {
              "action_id": "c20ad8da8b7d4d618af8aa1bde62f78a",
              "boot_id": "11111111-2222-3333-4444-555555555555",
              "cleanup_confirmed": true,
              "container_id": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
              "deployable": false,
              "deployment_verified": false,
              "generation": "owner-one",
              "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
              "model_loaded": false,
              "node_id": "n1",
              "origin": "isolated_image_imports",
              "packages": {
                "ray": {
                  "error": "ModuleNotFoundError",
                  "imported": false,
                  "module_file": null,
                  "version": null
                },
                "torch": {
                  "error": null,
                  "imported": true,
                  "module_file": "/opt/venv/lib/python3.12/site-packages/torch/__init__.py",
                  "version": "1.2.3"
                },
                "transformers": {
                  "error": null,
                  "imported": true,
                  "module_file": "/opt/venv/lib/python3.12/site-packages/transformers/__init__.py",
                  "version": "1.2.3"
                },
                "vllm": {
                  "error": null,
                  "imported": true,
                  "module_file": "/opt/venv/lib/python3.12/site-packages/vllm/__init__.py",
                  "version": "1.2.3"
                }
              },
              "python": "3.12.4",
              "reason": "imports_incomplete",
              "source": {
                "container_config_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                "container_id": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
                "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
              },
              "status": "failed",
              "task_id": "775e90a801bf4c0c96f5a35618f9cd40",
              "torch_cuda": "13.0",
              "version": 1
            }
          }
        },
        "outcome": "required_imports_confirmed",
        "plan_sha256": "e47b1c5a465bb0aedefff93fb54e046b49f8ac34e4d0b141ec64736b36878c1a",
        "reason": null,
        "recipe_id": "7552a8fecc44464fa4fb11ae523022e9",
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
        "version": 2
      }
    },
    "plan": {
      "assessment_plan": {
        "baseline_sha256": "04a42b2d5273aaf01c9d072af5afd213652935755ba0bb6286ff713f05ef837f",
        "baseline_task_id": "cca43850349b4b8c8f738b286526fdaf",
        "file_plan": {
          "baseline_task_id": "cca43850349b4b8c8f738b286526fdaf",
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
          "plan_sha256": "520fa3d96e28f7c2cc642a0f94284a356248ef92b36e70a438962f87b472de79",
          "recipe_id": "7552a8fecc44464fa4fb11ae523022e9",
          "revision": 2,
          "service_id": "chat1",
          "source_fingerprint": "a0acabe3787afd6cd7636169ce874ae397a05998651a77d4b97b56be022750ee",
          "source_id": "435a7a128dc845fcb444b880c6fd91f9",
          "source_revision": 1,
          "total_bytes": 16,
          "trusted_source": false,
          "version": 1
        },
        "plan_sha256": "98c210ebadeac23c5df3f5ebaf97d01fa6647603d1dbf4c269775942cc398c5c",
        "recipe_id": "7552a8fecc44464fa4fb11ae523022e9",
        "recipe_sha256": "98a6cb1882988211f48e43f269bad793fc70b655de9e8436a0cd8661e375c292",
        "revision": 2,
        "rules_version": 2,
        "version": 1
      },
      "assessment_sha256": "0cda0b87ad80a433d67f1b882f7bd98c6f5ea2639375d9d9eac5f6002eb75cb0",
      "assessment_task_id": "6ee683ec8d944be6a1dc02fc4c802a0f",
      "control_generation": "owner-one",
      "expires_at": 1794496959.672223,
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
      "plan_sha256": "e47b1c5a465bb0aedefff93fb54e046b49f8ac34e4d0b141ec64736b36878c1a",
      "recipe_id": "7552a8fecc44464fa4fb11ae523022e9",
      "recipe_sha256": "98a6cb1882988211f48e43f269bad793fc70b655de9e8436a0cd8661e375c292",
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
      "source_id": "435a7a128dc845fcb444b880c6fd91f9",
      "version": 2
    },
    "recipe": {
      "deployable": false,
      "description": "",
      "id": "7552a8fecc44464fa4fb11ae523022e9",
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
          "n1": 1794496359.65551
        },
        "protected": false,
        "registry_revision": 1,
        "service_id": "chat1",
        "version": 1,
        "weights_verified": false
      },
      "source_confirmed_at": 1794496359.667306,
      "source_id": "435a7a128dc845fcb444b880c6fd91f9",
      "source_revision": 1,
      "status": "draft",
      "weights_verified": false
    },
    "task": {
      "action": "verify_recipe_runtime",
      "actor": "uid:501",
      "created_at": 1794496359.674765,
      "id": "775e90a801bf4c0c96f5a35618f9cd40",
      "idem_key": "declared-runtime",
      "payload": {
        "assessment_task_id": "6ee683ec8d944be6a1dc02fc4c802a0f",
        "control_generation": "owner-one",
        "plan_sha256": "e47b1c5a465bb0aedefff93fb54e046b49f8ac34e4d0b141ec64736b36878c1a",
        "recipe_id": "7552a8fecc44464fa4fb11ae523022e9",
        "revision": 2
      },
      "status": "succeeded"
    }
  }
}
"""#
