import type { SlurmJob } from '@milabench/bujang';

export interface Execution {
    _id: number;
    meta: {
        cpu: {
            brand: string;
            count: number;

        };
        accelerators: {
            gpus: Array<{
                product: string;
                memory: string;
                driver: string;
            }>;
            system: {
                CUDA_DRIVER: string;
                DRIVER_VERSION: string;
                HIC_DRIVER: string;
                NVML_VERSION: string;
            };
        };
        os: {
            machine: string;
            sysname: string;
            release: string;
        };
        pytorch: {
            torch: string;
            /** From torch.version.cuda — preferred over build_settings.CUDA_VERSION */
            cuda?: string | null;
            /** From torch.version.hip — preferred over build_settings.HIP_VERSION */
            hip?: string | null;
            build_settings: {
                TORCH_VERSION: string;
                CUDA_VERSION?: string;
                HIP_VERSION?: string;
                CUDNN_VERSION?: string;
            };
        };
        milabench: {
            tag: string;
            commit: string;
            date: string;
        };
        system: {
            hostname: string;
            os: string;
            python: string;
        };
        timestamp: string;
    };
    name: string;
    namespace: string;
    status: string;
    created_time: string;
    visibility?: number;
    release_at?: string | null;
}

export interface Pack {
    _id: number;
    exec_id: number;
    created_time: string;
    name: string;
    tag: string;
    config: [key: string],
    command: [key: string]
}

export interface Metric {
    _id: number;
    exec_id: number;
    pack_id: number;

    order: number;

    name: string;
    namespace: string;
    value: number;
    unit: string;

    gpu_id: string;
    job_id: string;

}

export type EventType = "config" | "meta" | "start" | "data" | "stop" | "line" | "error" | "end";
export type PipeType = "data" | "stderr" | "stdout";

export interface BenchLogEntry {
    event: EventType;
    data: unknown;
    pipe: PipeType;
    tag: string;
}

export interface Summary {
    [key: string]: {
        [key: string]: number | string;
    };
}

export interface ApiError {
    message: string;
    status: number;
}

export interface Weight {
    _id: number;
    profile: string;
    pack: string;
    weight: number;
    priority: number;
    enabled: boolean;
    group1?: string;
    group2?: string;
    group3?: string;
    group4?: string;
}

export interface MetalJobSubmitResponse {
    status: "ok" | "no";
    job_id?: string;
    error?: string;
}

// Push-related types
export interface PushZipResponse {
    status: "OK" | "ERR";
    message: string;
}

export type PushFolderResponse = {
    status: "OK";
    success: string[];
    failures: Array<[string, string]>;
};

export interface MetalHost {
    name: string;
    url?: string;
    ssh?: string;
    remote_folder?: string;
    [key: string]: unknown;
}

export interface MetalJob extends SlurmJob {
    host: string;
}

export interface SavedQueryPayload {
    url: string;
    parameters: Record<string, unknown>;
}

export interface SavedQuery {
    _id: number;
    name: string;
    query: SavedQueryPayload;
    created_time: string;
}

/** A row of the `/api/report/fast` (and run-group composite-report) benchmark report. */
export interface FastReportRow {
    exec_id: number;
    bench: string;
    total: number;
    fail: number;
    n: number;
    ngpu: number;
    perf: number;
    sem: number;
    std: number;
    score: number;
    weight: number;
    enabled: number;
    log_score: number;
    order: number;
    weight_total: number;
}

/**
 * One batch-size/memory observation for a benchmark on a GPU, as returned by
 * `/api/scaling` — either from the `scaling_observations` DB table
 * (`ScalingObservation.as_api_dict`) or, as a fallback, parsed directly from
 * milabench's `config/scaling/*.yaml` snapshots (which may carry additional
 * ad hoc fields beyond the ones listed here).
 */
export interface ScalingObservation {
    gpu: string;
    bench: string;
    batch_size?: number;
    cpu?: number | null;
    memory?: number | null;
    torchmem?: number | null;
    jaxmem?: number | null;
    perf?: number | null;
    torch?: string | null;
    backend?: string | null;
    backend_version?: string | null;
    revision?: string | null;
    time?: number;
    [key: string]: unknown;
}

export interface RunGroup {
    _id: number;
    strategy: 'hardware' | 'config' | 'software' | 'manual';
    granularity: string | null;
    fingerprint: string | null;
    label: string;
    meta: Record<string, unknown> | null;
    created_at: string | null;
    updated_at: string | null;
    member_count?: number;
}
