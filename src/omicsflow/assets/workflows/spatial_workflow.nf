nextflow.enable.dsl = 2

params.input = null
params.output_dir = "./results"
params.threads = 8
params.singularity_cache = "/data/singularity"

include { SPATIAL_PREPROCESS; SPATIAL_BUILD_GRAPH; SPATIAL_DOMAINS; SPATIAL_VISUALIZATION } from "../modules/spatial/spatial_analysis.nf"

workflow {
    log.info "pipeline=${workflow.scriptName} out=${params.output_dir}"

    Channel.fromPath(params.input).set { h5ad_ch }

    SPATIAL_PREPROCESS(h5ad_ch.map { f -> tuple(f.baseName, f) })
    SPATIAL_BUILD_GRAPH(SPATIAL_PREPROCESS.out.h5ad)
    SPATIAL_DOMAINS(SPATIAL_BUILD_GRAPH.out.h5ad)
    SPATIAL_VISUALIZATION(SPATIAL_DOMAINS.out.h5ad)
}

